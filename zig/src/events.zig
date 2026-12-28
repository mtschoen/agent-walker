// events subcommand: emit one NDJSON record per accepted assistant turn.
// Reuses cost-mode's parse/dedup/filter/pricing verbatim (the shared helpers
// in main.zig); only aggregation differs — per-turn output instead of
// accumulated totals. Mirrors rust/src/events.rs and the cost-mode walk in
// main.zig. See ../SPEC.md §events for the full contract.

const std = @import("std");
const Allocator = std.mem.Allocator;
const main = @import("main.zig");
const pricing = @import("pricing.zig");
const model_selection = @import("model_selection.zig");
const walker_roots = @import("walker_roots.zig");

// ─── Args ────────────────────────────────────────────────────────────────────

const EventsArgs = struct {
    period: u64,
    /// Defaults to `now - period` when not supplied by the caller.
    win_start: f64,
    now_unix: f64,
    projects_root: []const u8,
    projects_root_explicit: bool = false,
    extra_roots: [][]const u8,
    archive_roots: [][]const u8 = &.{},
    read_config: bool,
};

fn parseArgs(alloc: Allocator, raw: [][]const u8) !EventsArgs {
    var period: u64 = 0;
    var win_start_raw: ?f64 = null;
    var now_override: ?f64 = null;
    var projects_root: ?[]const u8 = null;
    var extra_roots: std.ArrayList([]const u8) = .empty;
    var archive_roots: std.ArrayList([]const u8) = .empty;
    var read_config = true;

    var i: usize = 0;
    while (i < raw.len) {
        const flag = raw[i];
        i += 1;
        if (std.mem.eql(u8, flag, "--period")) {
            period = std.fmt.parseInt(u64, main.grab(raw, &i, "--period"), 10) catch main.die("events: --period: invalid");
        } else if (std.mem.eql(u8, flag, "--win-start")) {
            win_start_raw = std.fmt.parseFloat(f64, main.grab(raw, &i, "--win-start")) catch main.die("events: --win-start: invalid");
        } else if (std.mem.eql(u8, flag, "--now")) {
            now_override = std.fmt.parseFloat(f64, main.grab(raw, &i, "--now")) catch main.die("events: --now: invalid");
        } else if (std.mem.eql(u8, flag, "--projects-root")) {
            projects_root = main.grab(raw, &i, "--projects-root");
        } else if (std.mem.eql(u8, flag, "--extra-projects-root")) {
            try extra_roots.append(alloc, main.grab(raw, &i, "--extra-projects-root"));
        } else if (std.mem.eql(u8, flag, "--archive-root")) {
            try archive_roots.append(alloc, main.grab(raw, &i, "--archive-root"));
        } else if (std.mem.eql(u8, flag, "--no-config")) {
            read_config = false;
        } else if (std.mem.eql(u8, flag, "--version")) {
            main.writeStdout(main.VERSION ++ "\n");
            std.process.exit(0);
        } else {
            std.debug.print("walker: events: unknown flag: {s}\n", .{flag});
            std.process.exit(2);
        }
    }

    if (period == 0) main.die("events: --period is required");

    const now: f64 = now_override orelse main.nowUnix();
    // When --win-start is omitted, default to now - period (simplifies the
    // predicate to ts >= now - period, per SPEC §events).
    const win_start = win_start_raw orelse (now - @as(f64, @floatFromInt(period)));

    return EventsArgs{
        .period = period,
        .win_start = win_start,
        .now_unix = now,
        .projects_root = projects_root orelse try main.defaultRoot(alloc),
        .projects_root_explicit = projects_root != null,
        .extra_roots = try extra_roots.toOwnedSlice(alloc),
        .archive_roots = try archive_roots.toOwnedSlice(alloc),
        .read_config = read_config,
    };
}

// ─── Output record ───────────────────────────────────────────────────────────

const EventRecord = struct {
    ts: f64,
    usd: f64,
    model: []const u8, // owned (lowercased), valid for arena lifetime
    session_id: []const u8, // borrowed from the discover key
    slug: []const u8, // borrowed from the discover key
    id: []const u8, // owned copy of the turn id, valid for arena lifetime
};

fn recordLessThan(_: void, a: EventRecord, b: EventRecord) bool {
    // Sort by (ts, session_id, model), matching SPEC §events §Ordering and
    // the conformance multiset tiebreaker.
    if (a.ts != b.ts) return a.ts < b.ts;
    const sid_cmp = std.mem.order(u8, a.session_id, b.session_id);
    if (sid_cmp != .eq) return sid_cmp == .lt;
    return std.mem.order(u8, a.model, b.model) == .lt;
}

// ─── Per-group walker ────────────────────────────────────────────────────────

/// Walk one (slug, session_id) group and append an EventRecord for every
/// accepted assistant turn. Dedup is per-group via a local seen_ids set,
/// exactly matching cost-mode's walk_group contract in main.zig.
fn walkGroupEvents(
    alloc: Allocator,
    file_arena: *std.heap.ArenaAllocator,
    paths: []const []const u8,
    slug: []const u8,
    session_id: []const u8,
    cutoff: f64,
    out: *std.ArrayList(EventRecord),
) void {
    var seen = std.StringHashMap(void).init(alloc);
    defer {
        var it = seen.keyIterator();
        while (it.next()) |k| alloc.free(k.*);
        seen.deinit();
    }

    for (paths) |path| {
        // The worker arena lives for the whole run, so a buffer read there
        // would stay until exit; the file arena drops it after this file.
        defer main.releaseFileBuffer(file_arena);
        const data = main.readEntireFile(file_arena.allocator(), path) catch continue;

        var turns: model_selection.TurnReader = .{};
        var iter = std.mem.splitScalar(u8, data, '\n');
        while (iter.next()) |line| {
            processLine(alloc, line, &turns, &seen, slug, session_id, cutoff, out);
        }
    }
}

fn processLine(
    alloc: Allocator,
    raw: []const u8,
    turns: *model_selection.TurnReader,
    seen: *std.StringHashMap(void),
    slug: []const u8,
    session_id: []const u8,
    cutoff: f64,
    out: *std.ArrayList(EventRecord),
) void {
    const line = std.mem.trim(u8, raw, " \t\r\n");
    if (line.len == 0) return;

    const turn = turns.read(alloc, line) orelse return;

    // Filter 1: assistant role only.
    if (!turn.is_assistant) return;

    // Filter 2: dedup by message.id within this group.
    if (turn.message_id.len > 0) {
        if (seen.contains(turn.message_id)) return;
        // alloc is a worker arena: on a put failure the duped key is
        // reclaimed at arena deinit, so no manual free is needed.
        const key = alloc.dupe(u8, turn.message_id) catch return;
        seen.put(key, {}) catch return;
    }

    // Filter 3 + 4: timestamp must parse and pass the window predicate.
    const timestamp_seconds = main.parseTs(turn.timestamp) catch return;
    if (timestamp_seconds < cutoff) return;

    const usd = pricing.costFor(turn.usage, turn.model);

    // model is emitted lowercased (SPEC: "Lowercased model id ...").
    const model_lower = alloc.alloc(u8, turn.model.len) catch return;
    _ = std.ascii.lowerString(model_lower, turn.model);

    // The turn id outlives the file buffer the line came from, so copy it.
    const turn_id = alloc.dupe(u8, turn.message_id) catch return;

    out.append(alloc, .{
        .ts = timestamp_seconds,
        .usd = usd,
        .model = model_lower,
        .session_id = session_id,
        .slug = slug,
        .id = turn_id,
    }) catch return;
}

// ─── JSON string escaping ────────────────────────────────────────────────────

fn appendJsonString(buf: *std.ArrayList(u8), alloc: Allocator, s: []const u8) !void {
    try buf.append(alloc, '"');
    for (s) |c| {
        switch (c) {
            '"' => try buf.appendSlice(alloc, "\\\""),
            '\\' => try buf.appendSlice(alloc, "\\\\"),
            '\n' => try buf.appendSlice(alloc, "\\n"),
            '\r' => try buf.appendSlice(alloc, "\\r"),
            '\t' => try buf.appendSlice(alloc, "\\t"),
            8 => try buf.appendSlice(alloc, "\\b"),
            12 => try buf.appendSlice(alloc, "\\f"),
            else => {
                if (c < 0x20) {
                    const escaped = try std.fmt.allocPrint(alloc, "\\u{x:0>4}", .{c});
                    try buf.appendSlice(alloc, escaped);
                } else {
                    try buf.append(alloc, c);
                }
            },
        }
    }
    try buf.append(alloc, '"');
}

// ─── Parallel walk infrastructure ────────────────────────────────────────────

// One unit of work: a discovered (slug, session_id) group and its file paths.
const GroupWork = struct {
    slug: []const u8,
    session_id: []const u8,
    paths: []const []const u8,
};

// Lock-free group queue: workers fetchAdd a cursor and take the indexed group.
// Mirrors the cost-mode Queue in main.zig.
const EventsQueue = struct {
    items: []const GroupWork,
    cur: std.atomic.Value(usize),
    fn init(items: []const GroupWork) EventsQueue {
        return .{ .items = items, .cur = .init(0) };
    }
    fn pop(self: *EventsQueue) ?GroupWork {
        const i = self.cur.fetchAdd(1, .seq_cst);
        return if (i < self.items.len) self.items[i] else null;
    }
};

// Per-worker state: a private arena (so threads never share an allocator) and
// the records it collected. The arena outlives the merge+emit below (its
// deinit is deferred in run after emit), so EventRecord.model and .id — allocated
// here — stay valid; session_id/slug are borrowed from the run-level discover keys.
const WorkerSlot = struct {
    arena: std.heap.ArenaAllocator,
    files: std.heap.ArenaAllocator,
    records: std.ArrayList(EventRecord) = .empty,
};

fn worker(queue: *EventsQueue, slot: *WorkerSlot, cutoff: f64) void {
    const alloc = slot.arena.allocator();
    while (queue.pop()) |gw| {
        walkGroupEvents(alloc, &slot.files, gw.paths, gw.slug, gw.session_id, cutoff, &slot.records);
    }
}

// ─── Entry point ─────────────────────────────────────────────────────────────

pub fn run(gpa: Allocator, argv: [][]const u8) !void {
    var arena = std.heap.ArenaAllocator.init(gpa);
    defer arena.deinit();
    const alloc = arena.allocator();

    const args = try parseArgs(alloc, argv);

    // Effective cutoff = min(now - period, win_start), per SPEC §events.
    const period_cutoff = args.now_unix - @as(f64, @floatFromInt(args.period));
    const cutoff = @min(period_cutoff, args.win_start);

    const roots = try walker_roots.resolveRoots(alloc, args.projects_root, args.projects_root_explicit, args.extra_roots, args.archive_roots, args.read_config);
    if (roots.len == 0) {
        // Primary root doesn't exist — emit nothing, exit 0 (consistent with
        // cost-mode's empty-fleet case).
        return;
    }

    // discover applies the mtime prune using the same cutoff.
    var grp_map = try main.discoverGroups(alloc, roots, cutoff, true);

    // Flatten the discover map into a work list. Keys are "{slug}\x00{sid}"
    // (see main.addFile); split to recover slug and session_id.
    var work: std.ArrayList(GroupWork) = .empty;
    var it = grp_map.iterator();
    while (it.next()) |kv| {
        const key = kv.key_ptr.*;
        const sep = std.mem.indexOfScalar(u8, key, 0) orelse continue;
        try work.append(alloc, .{
            .slug = key[0..sep],
            .session_id = key[sep + 1 ..],
            .paths = kv.value_ptr.*.items,
        });
    }

    var records: std.ArrayList(EventRecord) = .empty;

    // Parallel walk, capped at 8 workers (matching cost mode). Events was
    // previously a serial loop here, which left it ~9x slower than the other
    // impls on a full fleet — the walk, not the emit, was the bottleneck.
    // Always uses the queue+thread shape (a single worker thread when
    // ncpu==1), matching cost/search/beacons-history; the old serial
    // special-case was a second, divergent code path for the same work.
    const ncpu = std.Thread.getCpuCount() catch 4;
    var nw: usize = @min(@as(usize, 8), @max(@as(usize, 1), ncpu));
    if (nw > work.items.len) nw = work.items.len;
    if (nw == 0) nw = 1; // empty work list: one worker drains immediately

    // The worker arenas own the EventRecord.model strings, so they must outlive
    // the emit below. Declare the cleanup at function scope - a block-scoped
    // defer would free them before emit reads rec.model, a use-after-free.
    var queue = EventsQueue.init(work.items);
    const slots = try alloc.alloc(WorkerSlot, nw);
    for (slots) |*s| s.* = .{
        .arena = std.heap.ArenaAllocator.init(std.heap.page_allocator),
        .files = std.heap.ArenaAllocator.init(std.heap.page_allocator),
    };
    defer for (slots) |*s| {
        s.arena.deinit();
        s.files.deinit();
    };

    {
        // The deferred join also runs when a later spawn fails, so no started
        // worker outlives the slot arenas the deferred deinit above releases.
        var threads = try std.ArrayList(std.Thread).initCapacity(alloc, slots.len);
        defer for (threads.items) |thread| thread.join();
        for (slots) |*slot| threads.appendAssumeCapacity(try std.Thread.spawn(.{}, worker, .{ &queue, slot, cutoff }));
    }

    for (slots) |*s| try records.appendSlice(alloc, s.records.items);

    // Sort for deterministic output: (ts, session_id, model).
    std.mem.sort(EventRecord, records.items, {}, recordLessThan);

    // Emit NDJSON — one line per record, field order fixed per SPEC:
    // ts, usd, model, session_id, slug, id. Numbers format into a reused stack
    // buffer (no per-field heap alloc) and the whole payload is written once.
    var buf: std.ArrayList(u8) = .empty;
    try buf.ensureTotalCapacity(alloc, records.items.len * 128);
    var num_buf: [64]u8 = undefined;
    for (records.items) |rec| {
        try buf.appendSlice(alloc, "{\"ts\":");
        try buf.appendSlice(alloc, std.fmt.bufPrint(&num_buf, "{d}", .{rec.ts}) catch unreachable);
        try buf.appendSlice(alloc, ",\"usd\":");
        try buf.appendSlice(alloc, std.fmt.bufPrint(&num_buf, "{d}", .{rec.usd}) catch unreachable);
        try buf.appendSlice(alloc, ",\"model\":");
        try appendJsonString(&buf, alloc, rec.model);
        try buf.appendSlice(alloc, ",\"session_id\":");
        try appendJsonString(&buf, alloc, rec.session_id);
        try buf.appendSlice(alloc, ",\"slug\":");
        try appendJsonString(&buf, alloc, rec.slug);
        try buf.appendSlice(alloc, ",\"id\":");
        try appendJsonString(&buf, alloc, rec.id);
        try buf.appendSlice(alloc, "}\n");
    }
    main.writeStdout(buf.items);
}

// ─── Tests ───────────────────────────────────────────────────────────────────

test "core: an events line with trailing content is skipped and does not claim its id" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    const line = "{\"timestamp\":\"2026-05-10T11:30:00Z\",\"message\":{\"role\":\"assistant\",\"id\":\"m\",\"model\":\"claude-sonnet-4-5\",\"usage\":{\"input_tokens\":1000000}}}";
    var seen = std.StringHashMap(void).init(alloc);
    var records: std.ArrayList(EventRecord) = .empty;
    var turns: model_selection.TurnReader = .{};
    processLine(alloc, line ++ " xyz", &turns, &seen, "slug", "sid", 0.0, &records);
    processLine(alloc, line ++ "}", &turns, &seen, "slug", "sid", 0.0, &records);
    processLine(alloc, line ++ "{\"x\":1}", &turns, &seen, "slug", "sid", 0.0, &records);
    try std.testing.expectEqual(@as(usize, 0), records.items.len);
    processLine(alloc, line, &turns, &seen, "slug", "sid", 0.0, &records);
    try std.testing.expectEqual(@as(usize, 1), records.items.len);
    try std.testing.expectApproxEqAbs(@as(f64, 3.0), records.items[0].usd, 1e-9);
    try std.testing.expectEqualStrings("m", records.items[0].id);
}

test "core: an events line with no message id carries an empty id and is not deduplicated" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    const line = "{\"timestamp\":\"2026-05-10T11:30:00Z\",\"message\":{\"role\":\"assistant\",\"model\":\"claude-sonnet-4-5\"}}";
    var seen = std.StringHashMap(void).init(alloc);
    var records: std.ArrayList(EventRecord) = .empty;
    var turns: model_selection.TurnReader = .{};
    processLine(alloc, line, &turns, &seen, "slug", "sid", 0.0, &records);
    processLine(alloc, line, &turns, &seen, "slug", "sid", 0.0, &records);
    try std.testing.expectEqual(@as(usize, 2), records.items.len);
    try std.testing.expectEqualStrings("", records.items[0].id);
}
