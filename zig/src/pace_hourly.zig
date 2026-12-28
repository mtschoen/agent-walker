// pace-hourly subcommand: hourly USD buckets since --win-start (the weekly
// pace needle). Same discovery, grouping and per-group dedup as cost mode,
// but its own filter order: a message id is marked seen only after the line
// passes every other check, and a turn with no model borrows the most recent
// model accepted earlier in the same file. See ../SPEC.md "pace-hourly" and
// cpp/pace_hourly.cpp.

const std = @import("std");
const Allocator = std.mem.Allocator;
const main = @import("main.zig");
const pricing = @import("pricing.zig");
const model_selection = @import("model_selection.zig");
const walker_roots = @import("walker_roots.zig");

const USAGE_LINE = "usage: agent-walker pace-hourly --win-start <unix> [--now <unix>] [--pool gemini|3p] [root flags]\n";

// ─── Arguments ───────────────────────────────────────────────────────────────

const Args = struct {
    win_start: f64 = 0.0,
    win_start_set: bool = false,
    now: ?f64 = null,
    pool: ?pricing.Pool = null,
    projects_root: ?[]const u8 = null,
    extra_roots: []const []const u8 = &.{},
    archive_roots: []const []const u8 = &.{},
    read_config: bool = true,
    show_version: bool = false,
};

/// Parsed arguments, or the usage-error text to print (exit 2).
const ParseResult = union(enum) {
    args: Args,
    failure: []const u8,
};

fn takesValue(flag: []const u8) bool {
    const flags = [_][]const u8{ "--win-start", "--now", "--pool", "--projects-root", "--extra-projects-root", "--archive-root" };
    for (flags) |candidate| {
        if (std.mem.eql(u8, flag, candidate)) return true;
    }
    return false;
}

// Decimal grammar only (sign, digits, fraction, exponent), like the other
// ports: std.fmt.parseFloat would also take hex floats and underscores.
fn parseFinite(text: []const u8) ?f64 {
    for (text) |character| {
        if (std.mem.indexOfScalar(u8, "0123456789+-.eE", character) == null) return null;
    }
    const value = std.fmt.parseFloat(f64, text) catch return null;
    return if (std.math.isFinite(value)) value else null;
}

fn parseArgs(alloc: Allocator, raw: []const []const u8) !ParseResult {
    var args: Args = .{};
    var extras: std.ArrayList([]const u8) = .empty;
    var archives: std.ArrayList([]const u8) = .empty;
    var index: usize = 0;
    while (index < raw.len) : (index += 1) {
        const flag = raw[index];
        if (takesValue(flag) and index + 1 >= raw.len)
            return .{ .failure = try std.fmt.allocPrint(alloc, "{s} needs a value", .{flag}) };
        if (std.mem.eql(u8, flag, "--win-start")) {
            index += 1;
            args.win_start = parseFinite(raw[index]) orelse return .{ .failure = "--win-start: invalid number" };
            args.win_start_set = true;
        } else if (std.mem.eql(u8, flag, "--now")) {
            index += 1;
            args.now = parseFinite(raw[index]) orelse return .{ .failure = "--now: invalid number" };
        } else if (std.mem.eql(u8, flag, "--pool")) {
            index += 1;
            if (std.mem.eql(u8, raw[index], "gemini")) {
                args.pool = .gemini;
            } else if (std.mem.eql(u8, raw[index], "3p")) {
                args.pool = .third_party;
            } else {
                return .{ .failure = "--pool: expected gemini or 3p" };
            }
        } else if (std.mem.eql(u8, flag, "--projects-root")) {
            index += 1;
            args.projects_root = raw[index];
        } else if (std.mem.eql(u8, flag, "--extra-projects-root")) {
            index += 1;
            try extras.append(alloc, raw[index]);
        } else if (std.mem.eql(u8, flag, "--archive-root")) {
            index += 1;
            try archives.append(alloc, raw[index]);
        } else if (std.mem.eql(u8, flag, "--no-config")) {
            args.read_config = false;
        } else if (std.mem.eql(u8, flag, "--version")) {
            args.show_version = true;
            return .{ .args = args };
        } else {
            return .{ .failure = try std.fmt.allocPrint(alloc, "unknown flag: {s}", .{flag}) };
        }
    }
    if (!args.win_start_set) return .{ .failure = "--win-start is required" };
    args.extra_roots = try extras.toOwnedSlice(alloc);
    args.archive_roots = try archives.toOwnedSlice(alloc);
    return .{ .args = args };
}

// ─── Buckets ─────────────────────────────────────────────────────────────────

/// Upper bound on the bucket count (about 114 years of hours), so a huge
/// --now cannot ask for a giant allocation.
const MAXIMUM_BUCKETS: f64 = 1_000_000.0;

/// max(1, floor((now - win_start) / 3600) + 1), or null past the bound.
fn bucketCount(win_start: f64, now: f64) ?usize {
    const hours = @floor((now - win_start) / 3600.0) + 1.0;
    if (hours > MAXIMUM_BUCKETS) return null;
    return if (hours < 1.0) 1 else @intFromFloat(hours);
}

// ─── Group walk ──────────────────────────────────────────────────────────────

const WalkSettings = struct {
    win_start: f64,
    buckets: usize,
    pool: ?pricing.Pool,
};

/// One accepted turn's USD and the hourly bucket it lands in.
const BucketCost = struct { index: usize, cost: f64 };

/// One line through the pace-hourly accept rules. Returns the bucket and cost
/// to add, or null when the line is dropped or filtered out. Updates the
/// group's seen ids and the file's carried model.
fn acceptLine(
    scratch: Allocator,
    raw: []const u8,
    settings: WalkSettings,
    seen: *std.StringHashMap(void),
    carried_model: *[]const u8,
    turns: *model_selection.TurnReader,
) ?BucketCost {
    const line = std.mem.trim(u8, raw, " \t\r\n");
    if (line.len == 0) return null;
    const turn = turns.read(scratch, line) orelse return null;
    if (!turn.is_assistant) return null;
    if (turn.message_id.len > 0 and seen.contains(turn.message_id)) return null;
    const timestamp_seconds = main.parseTs(turn.timestamp) catch return null;
    if (timestamp_seconds < settings.win_start) return null;
    // The id is marked only now: a truncated or out-of-window copy must not
    // suppress a later valid copy of the same message. scratch is a worker
    // arena, so a failed put is reclaimed with it.
    if (turn.message_id.len > 0) {
        const key = scratch.dupe(u8, turn.message_id) catch return null;
        seen.put(key, {}) catch return null;
    }
    if (turn.model.len > 0) carried_model.* = turn.model;

    if (settings.pool) |pool| {
        if (!(turn.is_antigravity and pricing.poolForModel(carried_model.*) == pool)) return null;
    }
    const hours = @floor((timestamp_seconds - settings.win_start) / 3600.0);
    if (hours >= @as(f64, @floatFromInt(settings.buckets))) return null;
    return .{ .index = @intFromFloat(hours), .cost = pricing.costFor(turn.usage, carried_model.*) };
}

/// Walks one group. Per-line scratch lives in `scratch` (reset by the caller
/// between groups); each file's buffer lives in `file_arena` only until its
/// lines are consumed; the returned costs live in `result_alloc`.
fn walkGroup(scratch: Allocator, file_arena: *std.heap.ArenaAllocator, result_alloc: Allocator, paths: []const []const u8, settings: WalkSettings) []const BucketCost {
    var found: std.ArrayList(BucketCost) = .empty;
    var seen = std.StringHashMap(void).init(scratch);
    for (paths) |path| {
        defer main.releaseFileBuffer(file_arena);
        const data = main.readEntireFile(file_arena.allocator(), path) catch continue;
        // A model never carries across files, and the slice points into data.
        var carried_model: []const u8 = "";
        var turns: model_selection.TurnReader = .{};
        var lines = std.mem.splitScalar(u8, data, '\n');
        while (lines.next()) |line| {
            const accepted = acceptLine(scratch, line, settings, &seen, &carried_model, &turns) orelse continue;
            found.append(result_alloc, accepted) catch continue;
        }
    }
    return found.items;
}

// ─── Parallel walk ───────────────────────────────────────────────────────────

const WalkContext = struct {
    groups: []const []const []const u8,
    settings: WalkSettings,
    results: [][]const BucketCost,
    next_group: std.atomic.Value(usize) = .init(0),
};

// Per-worker state: a scratch arena reset between groups, a file arena reset
// after every file, and a result arena that keeps every group's costs until
// the merge.
const WorkerSlot = struct {
    scratch: std.heap.ArenaAllocator,
    files: std.heap.ArenaAllocator,
    results: std.heap.ArenaAllocator,
};

fn worker(context: *WalkContext, slot: *WorkerSlot) void {
    while (true) {
        const index = context.next_group.fetchAdd(1, .seq_cst);
        if (index >= context.groups.len) break;
        _ = slot.scratch.reset(.retain_capacity);
        context.results[index] = walkGroup(slot.scratch.allocator(), &slot.files, slot.results.allocator(), context.groups[index], context.settings);
    }
}

// ─── Output ──────────────────────────────────────────────────────────────────

fn formatOutput(alloc: Allocator, hourly: []const f64, win_start: f64, files_walked: usize, groups: usize, elapsed_ms: u64) ![]u8 {
    var out: std.ArrayList(u8) = .empty;
    try out.appendSlice(alloc, "{\"hourly\":[");
    for (hourly, 0..) |cost, index| {
        if (index != 0) try out.append(alloc, ',');
        try out.appendSlice(alloc, try std.fmt.allocPrint(alloc, "{d:.6}", .{cost}));
    }
    try out.appendSlice(alloc, try std.fmt.allocPrint(
        alloc,
        "],\"win_start\":{d},\"buckets\":{d},\"files_walked\":{d},\"groups\":{d},\"elapsed_ms\":{d}}}\n",
        .{ win_start, hourly.len, files_walked, groups, elapsed_ms },
    ));
    return out.items;
}

// ─── Entry point ─────────────────────────────────────────────────────────────

fn usageFailure(alloc: Allocator, message: []const u8) noreturn {
    const text = std.fmt.allocPrint(alloc, "walker: pace-hourly: {s}\n" ++ USAGE_LINE, .{message}) catch "walker: pace-hourly: usage error\n";
    main.writeStderr(text);
    std.process.exit(2);
}

pub fn run(gpa: Allocator, argv: []const []const u8) !void {
    const started = main.perfNow();
    var arena = std.heap.ArenaAllocator.init(gpa);
    defer arena.deinit();
    const alloc = arena.allocator();

    const args = switch (try parseArgs(alloc, argv)) {
        .args => |parsed| parsed,
        .failure => |message| usageFailure(alloc, message),
    };
    if (args.show_version) {
        main.writeStdout(main.VERSION ++ "\n");
        return;
    }

    const now = args.now orelse main.nowUnix();
    const buckets = bucketCount(args.win_start, now) orelse
        usageFailure(alloc, "window too long (more than 1000000 hourly buckets between --win-start and --now)");
    const settings: WalkSettings = .{ .win_start = args.win_start, .buckets = buckets, .pool = args.pool };

    const primary = if (args.projects_root) |root| try alloc.dupe(u8, root) else try main.defaultRoot(alloc);
    const roots = try walker_roots.resolveRoots(alloc, primary, args.projects_root != null, args.extra_roots, args.archive_roots, args.read_config);
    var group_map = try main.discoverGroups(alloc, roots, args.win_start, true);

    var files_walked: usize = 0;
    var group_list: std.ArrayList([]const []const u8) = .empty;
    var values = group_map.valueIterator();
    while (values.next()) |paths| {
        files_walked += paths.items.len;
        try group_list.append(alloc, paths.items);
    }

    const results = try alloc.alloc([]const BucketCost, group_list.items.len);
    var context: WalkContext = .{ .groups = group_list.items, .settings = settings, .results = results };

    const cpu_count = std.Thread.getCpuCount() catch 4;
    const worker_count = @max(@as(usize, 1), @min(@min(@as(usize, 8), cpu_count), group_list.items.len));
    const slots = try alloc.alloc(WorkerSlot, worker_count);
    for (slots) |*slot| slot.* = .{
        .scratch = std.heap.ArenaAllocator.init(std.heap.page_allocator),
        .files = std.heap.ArenaAllocator.init(std.heap.page_allocator),
        .results = std.heap.ArenaAllocator.init(std.heap.page_allocator),
    };
    defer for (slots) |*slot| {
        slot.scratch.deinit();
        slot.files.deinit();
        slot.results.deinit();
    };
    {
        // The deferred join also runs when a later spawn fails, so no started
        // worker outlives the slots and context the deferred frees release.
        var threads = try std.ArrayList(std.Thread).initCapacity(alloc, slots.len);
        defer for (threads.items) |thread| thread.join();
        for (slots) |*slot| threads.appendAssumeCapacity(try std.Thread.spawn(.{}, worker, .{ &context, slot }));
    }

    const hourly = try alloc.alloc(f64, buckets);
    @memset(hourly, 0.0);
    for (results) |group_costs| {
        for (group_costs) |entry| hourly[entry.index] += entry.cost;
    }

    const elapsed_ms: u64 = @intCast(@divTrunc((main.perfNow() - started) * 1000, main.perfFreq()));
    main.writeStdout(try formatOutput(alloc, hourly, args.win_start, files_walked, group_list.items.len, elapsed_ms));
}

// ─── Tests ───────────────────────────────────────────────────────────────────

fn parseOk(arena: *std.heap.ArenaAllocator, raw: []const []const u8) !Args {
    return switch (try parseArgs(arena.allocator(), raw)) {
        .args => |args| args,
        .failure => error.UnexpectedFailure,
    };
}

fn parseFailure(arena: *std.heap.ArenaAllocator, raw: []const []const u8) ![]const u8 {
    return switch (try parseArgs(arena.allocator(), raw)) {
        .args => error.UnexpectedSuccess,
        .failure => |message| message,
    };
}

test "core: parseArgs reads every flag" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const args = try parseOk(&arena, &.{
        "--win-start",           "12.5", "--now",                 "99", "--pool",         "gemini", "--projects-root", "p",
        "--extra-projects-root", "e1",   "--extra-projects-root", "e2", "--archive-root", "a",      "--no-config",
    });
    try std.testing.expectEqual(@as(f64, 12.5), args.win_start);
    try std.testing.expectEqual(@as(f64, 99), args.now.?);
    try std.testing.expectEqual(pricing.Pool.gemini, args.pool.?);
    try std.testing.expectEqualStrings("p", args.projects_root.?);
    try std.testing.expectEqual(@as(usize, 2), args.extra_roots.len);
    try std.testing.expectEqualStrings("a", args.archive_roots[0]);
    try std.testing.expect(!args.read_config);
    const third_party = try parseOk(&arena, &.{ "--win-start", "0", "--pool", "3p" });
    try std.testing.expectEqual(pricing.Pool.third_party, third_party.pool.?);
    try std.testing.expect(third_party.read_config);
    try std.testing.expect((try parseOk(&arena, &.{"--version"})).show_version);
}

test "core: parseArgs reports usage errors" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    try std.testing.expectEqualStrings("--win-start is required", try parseFailure(&arena, &.{"--no-config"}));
    try std.testing.expectEqualStrings("--win-start needs a value", try parseFailure(&arena, &.{"--win-start"}));
    try std.testing.expectEqualStrings("--now needs a value", try parseFailure(&arena, &.{ "--win-start", "0", "--now" }));
    try std.testing.expectEqualStrings("--win-start: invalid number", try parseFailure(&arena, &.{ "--win-start", "x" }));
    try std.testing.expectEqualStrings("--win-start: invalid number", try parseFailure(&arena, &.{ "--win-start", "nan" }));
    try std.testing.expectEqualStrings("--win-start: invalid number", try parseFailure(&arena, &.{ "--win-start", "0x10" }));
    try std.testing.expectEqualStrings("--win-start: invalid number", try parseFailure(&arena, &.{ "--win-start", "0x1p3" }));
    try std.testing.expectEqualStrings("--now: invalid number", try parseFailure(&arena, &.{ "--win-start", "0", "--now", "1_0" }));
    try std.testing.expectEqualStrings("--win-start: invalid number", try parseFailure(&arena, &.{ "--win-start", " 10" }));
    try std.testing.expectEqualStrings("--now: invalid number", try parseFailure(&arena, &.{ "--win-start", "0", "--now", "inf" }));
    try std.testing.expectEqualStrings("--pool: expected gemini or 3p", try parseFailure(&arena, &.{ "--win-start", "0", "--pool", "x" }));
    try std.testing.expectEqualStrings("unknown flag: --period", try parseFailure(&arena, &.{ "--win-start", "0", "--period", "5" }));
}

test "core: bucketCount is max(1, floor(hours) + 1) up to the bound" {
    try std.testing.expectEqual(@as(?usize, 1), bucketCount(100.0, 100.0));
    try std.testing.expectEqual(@as(?usize, 1), bucketCount(100.0, 50.0));
    try std.testing.expectEqual(@as(?usize, 1), bucketCount(0.0, 3599.0));
    try std.testing.expectEqual(@as(?usize, 2), bucketCount(0.0, 3600.0));
    try std.testing.expectEqual(@as(?usize, 1_000_000), bucketCount(0.0, 999_999.0 * 3600.0));
    try std.testing.expectEqual(@as(?usize, null), bucketCount(0.0, 1_000_000.0 * 3600.0));
}

test "core: formatOutput keeps the SPEC key order and six decimals" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const text = try formatOutput(arena.allocator(), &.{ 0.0, 1.25 }, 1780000000.0, 3, 2, 7);
    try std.testing.expectEqualStrings(
        "{\"hourly\":[0.000000,1.250000],\"win_start\":1780000000,\"buckets\":2,\"files_walked\":3,\"groups\":2,\"elapsed_ms\":7}\n",
        text,
    );
}

const TestLine = struct {
    timestamp: []const u8,
    id: []const u8,
    model: []const u8,
    input_tokens: u64,
};

fn claudeLine(arena: *std.heap.ArenaAllocator, line: TestLine) ![]const u8 {
    return std.fmt.allocPrint(
        arena.allocator(),
        "{{\"timestamp\":\"{s}\",\"message\":{{\"role\":\"assistant\",\"id\":\"{s}\",\"model\":\"{s}\",\"usage\":{{\"input_tokens\":{d}}}}}}}",
        .{ line.timestamp, line.id, line.model, line.input_tokens },
    );
}

// 2026-05-10T00:00:00Z
const test_window_start: f64 = 1778371200.0;

fn testSettings(pool: ?pricing.Pool) WalkSettings {
    return .{ .win_start = test_window_start, .buckets = 3, .pool = pool };
}

test "core: acceptLine applies the pace-hourly accept rules" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    var seen = std.StringHashMap(void).init(alloc);
    var carried: []const u8 = "";
    var turns: model_selection.TurnReader = .{};
    const settings = testSettings(null);
    const million: u64 = 1_000_000;

    // In window: bucket 0, opus 5.5 input at $4 per MTok.
    const first = acceptLine(alloc, try claudeLine(&arena, .{ .timestamp = "2026-05-10T00:10:00Z", .id = "m1", .model = "claude-opus-5-5", .input_tokens = million }), settings, &seen, &carried, &turns).?;
    try std.testing.expectEqual(@as(usize, 0), first.index);
    try std.testing.expectApproxEqAbs(@as(f64, 4.0), first.cost, 1e-9);
    // A duplicate id, blank line, non-turn, bad timestamp and early turn are dropped.
    try std.testing.expect(acceptLine(alloc, try claudeLine(&arena, .{ .timestamp = "2026-05-10T00:20:00Z", .id = "m1", .model = "claude-opus-5-5", .input_tokens = 9 }), settings, &seen, &carried, &turns) == null);
    try std.testing.expect(acceptLine(alloc, "  \r", settings, &seen, &carried, &turns) == null);
    try std.testing.expect(acceptLine(alloc, "[1]", settings, &seen, &carried, &turns) == null);
    try std.testing.expect(acceptLine(alloc, "{\"message\":{\"role\":\"user\"}}", settings, &seen, &carried, &turns) == null);
    try std.testing.expect(acceptLine(alloc, try claudeLine(&arena, .{ .timestamp = "", .id = "no-time", .model = "claude-opus-5-5", .input_tokens = 5 }), settings, &seen, &carried, &turns) == null);
    try std.testing.expect(acceptLine(alloc, try claudeLine(&arena, .{ .timestamp = "2026-05-09T23:00:00Z", .id = "early", .model = "claude-opus-5-5", .input_tokens = 5 }), settings, &seen, &carried, &turns) == null);
    // A turn past the last bucket is dropped but still feeds the model carry.
    try std.testing.expect(acceptLine(alloc, try claudeLine(&arena, .{ .timestamp = "2026-05-10T09:00:00Z", .id = "late", .model = "claude-sonnet-4-6", .input_tokens = 5 }), settings, &seen, &carried, &turns) == null);
    try std.testing.expectEqualStrings("claude-sonnet-4-6", carried);
    // No model: takes the carried one; bucket 1.
    const carried_turn = acceptLine(alloc, try claudeLine(&arena, .{ .timestamp = "2026-05-10T01:10:00Z", .id = "", .model = "", .input_tokens = million }), settings, &seen, &carried, &turns).?;
    try std.testing.expectEqual(@as(usize, 1), carried_turn.index);
    try std.testing.expectApproxEqAbs(@as(f64, 3.0), carried_turn.cost, 1e-9);
}

test "core: an invalid copy does not suppress a later valid copy of the same id" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    var seen = std.StringHashMap(void).init(alloc);
    var carried: []const u8 = "";
    var turns: model_selection.TurnReader = .{};
    const settings = testSettings(null);
    try std.testing.expect(acceptLine(alloc, try claudeLine(&arena, .{ .timestamp = "", .id = "dup", .model = "claude-opus-5-5", .input_tokens = 9 }), settings, &seen, &carried, &turns) == null);
    try std.testing.expect(acceptLine(alloc, try claudeLine(&arena, .{ .timestamp = "2026-05-09T23:00:00Z", .id = "dup", .model = "claude-opus-5-5", .input_tokens = 9 }), settings, &seen, &carried, &turns) == null);
    const valid = acceptLine(alloc, try claudeLine(&arena, .{ .timestamp = "2026-05-10T00:05:00Z", .id = "dup", .model = "claude-opus-5-5", .input_tokens = 1_000_000 }), settings, &seen, &carried, &turns).?;
    try std.testing.expectApproxEqAbs(@as(f64, 4.0), valid.cost, 1e-9);
}

test "core: --pool counts only Antigravity turns of that pool, using the carried model" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    const planner = "{\"type\":\"PLANNER_RESPONSE\",\"step_index\":1,\"created_at\":\"2026-05-10T02:05:00Z\",\"model\":\"gemini-3-pro\",\"input_tokens\":1000000}";
    const planner_no_model = "{\"type\":\"PLANNER_RESPONSE\",\"step_index\":2,\"created_at\":\"2026-05-10T02:06:00Z\",\"input_tokens\":1000000}";
    const claude = try claudeLine(&arena, .{ .timestamp = "2026-05-10T02:07:00Z", .id = "c1", .model = "claude-opus-5-5", .input_tokens = 1_000_000 });

    var seen = std.StringHashMap(void).init(alloc);
    var carried: []const u8 = "";
    var turns: model_selection.TurnReader = .{};
    const gemini = testSettings(.gemini);
    try std.testing.expectEqual(@as(usize, 2), acceptLine(alloc, planner, gemini, &seen, &carried, &turns).?.index);
    try std.testing.expectApproxEqAbs(@as(f64, 3.0), acceptLine(alloc, planner_no_model, gemini, &seen, &carried, &turns).?.cost, 1e-9);
    try std.testing.expect(acceptLine(alloc, claude, gemini, &seen, &carried, &turns) == null);

    var other_seen = std.StringHashMap(void).init(alloc);
    var other_carried: []const u8 = "";
    const third_party = testSettings(.third_party);
    try std.testing.expect(acceptLine(alloc, planner, third_party, &other_seen, &other_carried, &turns) == null);
    try std.testing.expect(acceptLine(alloc, claude, third_party, &other_seen, &other_carried, &turns) == null);

    var plain_seen = std.StringHashMap(void).init(alloc);
    var plain_carried: []const u8 = "";
    try std.testing.expect(acceptLine(alloc, claude, testSettings(null), &plain_seen, &plain_carried, &turns) != null);
}

test "core: a line with trailing content is dropped and does not claim its id" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    var seen = std.StringHashMap(void).init(alloc);
    var carried: []const u8 = "";
    var turns: model_selection.TurnReader = .{};
    const line = try claudeLine(&arena, .{ .timestamp = "2026-05-10T00:05:00Z", .id = "dup", .model = "claude-opus-5-5", .input_tokens = 1_000_000 });
    for ([_][]const u8{ " xyz", "}", "{\"x\":1}" }) |trailing| {
        const joined = try std.mem.concat(alloc, u8, &.{ line, trailing });
        try std.testing.expect(acceptLine(alloc, joined, testSettings(null), &seen, &carried, &turns) == null);
    }
    try std.testing.expectApproxEqAbs(@as(f64, 4.0), acceptLine(alloc, line, testSettings(null), &seen, &carried, &turns).?.cost, 1e-9);
}
