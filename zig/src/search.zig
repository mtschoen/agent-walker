// Search subcommand: substring / minimal-regex match across transcript content.
// Mirrors rust/src/search.rs and go/search.go. Zig port keeps the
// "regex-free stdlib" style of beacons.zig — the matcher here implements only
// the regex surface the conformance fixtures exercise (`foo\d+` plus the
// common escape classes), not full PCRE.

const std = @import("std");
const builtin = @import("builtin");
const Allocator = std.mem.Allocator;
const main = @import("main.zig");
const walker_roots = @import("walker_roots.zig");
const archive = @import("archive.zig");

const is_windows = main.is_windows;
const is_darwin = main.is_darwin;
const PATH_SEP = main.PATH_SEP;

// ─── Args ────────────────────────────────────────────────────────────────────

const Role = enum { user, assistant, both };
const Format = enum { pretty, jsonl };

const SearchArgs = struct {
    pattern: []const u8,
    regex: bool,
    case_sensitive: bool,
    role: Role,
    since: ?f64,
    until: ?f64,
    cwd: ?CwdFilter,
    context: u32,
    limit: u32,
    count_only: bool,
    include_tool_blocks: bool,
    include_queue_ops: bool,
    format: Format,
    snippet_chars: u32,
    transcript_format: ?walker_roots.TranscriptFormat,
    projects_root: ?[]const u8,
    extra_roots: [][]const u8,
    archive_roots: [][]const u8,
    read_config: bool,
    now_unix: f64,
};

fn parseArgs(alloc: Allocator, raw: [][]const u8) !SearchArgs {
    var pattern: ?[]const u8 = null;
    var regex = false;
    var case_sensitive = false;
    var role: Role = .both;
    var since_raw: ?[]const u8 = null;
    var until_raw: ?[]const u8 = null;
    var cwd: ?[]const u8 = null;
    var any_cwd_explicit = false;
    var context: u32 = 1;
    var limit: u32 = 50;
    var count_only = false;
    var include_tool_blocks = false;
    var include_queue_ops = false;
    var format: Format = .pretty;
    var snippet_chars: u32 = 240;
    var transcript_format: ?walker_roots.TranscriptFormat = null;
    var projects_root: ?[]const u8 = null;
    var extra_roots: std.ArrayList([]const u8) = .empty;
    var archive_roots: std.ArrayList([]const u8) = .empty;
    var read_config = true;
    var now_override: ?f64 = null;

    var i: usize = 0;
    while (i < raw.len) {
        const arg = raw[i];
        i += 1;
        if (std.mem.eql(u8, arg, "--regex")) {
            regex = true;
        } else if (std.mem.eql(u8, arg, "--case-sensitive")) {
            case_sensitive = true;
        } else if (std.mem.eql(u8, arg, "--role")) {
            const v = main.grab(raw, &i, "--role");
            if (std.mem.eql(u8, v, "user")) role = .user else if (std.mem.eql(u8, v, "assistant")) role = .assistant else if (std.mem.eql(u8, v, "both")) role = .both else {
                writeStderrFmt(alloc, "walker: search: --role: invalid value {s}; expected user|assistant|both\n", .{v});
                std.process.exit(2);
            }
        } else if (std.mem.eql(u8, arg, "--since")) {
            since_raw = main.grab(raw, &i, "--since");
        } else if (std.mem.eql(u8, arg, "--until")) {
            until_raw = main.grab(raw, &i, "--until");
        } else if (std.mem.eql(u8, arg, "--cwd")) {
            cwd = main.grab(raw, &i, "--cwd");
        } else if (std.mem.eql(u8, arg, "--any-cwd")) {
            any_cwd_explicit = true;
        } else if (std.mem.eql(u8, arg, "--context")) {
            context = std.fmt.parseInt(u32, main.grab(raw, &i, "--context"), 10) catch {
                writeStderrFmt(alloc, "walker: search: --context: invalid value\n", .{});
                std.process.exit(2);
            };
        } else if (std.mem.eql(u8, arg, "--limit")) {
            limit = std.fmt.parseInt(u32, main.grab(raw, &i, "--limit"), 10) catch {
                writeStderrFmt(alloc, "walker: search: --limit: invalid value\n", .{});
                std.process.exit(2);
            };
        } else if (std.mem.eql(u8, arg, "--count-only")) {
            count_only = true;
        } else if (std.mem.eql(u8, arg, "--include-tool-blocks")) {
            include_tool_blocks = true;
        } else if (std.mem.eql(u8, arg, "--include-queue-ops")) {
            include_queue_ops = true;
        } else if (std.mem.eql(u8, arg, "--format")) {
            const v = main.grab(raw, &i, "--format");
            if (std.mem.eql(u8, v, "pretty")) format = .pretty else if (std.mem.eql(u8, v, "jsonl")) format = .jsonl else {
                writeStderrFmt(alloc, "walker: search: --format: invalid value {s}; expected pretty|jsonl\n", .{v});
                std.process.exit(2);
            }
        } else if (std.mem.eql(u8, arg, "--snippet-chars")) {
            snippet_chars = std.fmt.parseInt(u32, main.grab(raw, &i, "--snippet-chars"), 10) catch {
                writeStderrFmt(alloc, "walker: search: --snippet-chars: invalid value\n", .{});
                std.process.exit(2);
            };
        } else if (std.mem.eql(u8, arg, "--transcript-format")) {
            const value = main.grab(raw, &i, "--transcript-format");
            if (std.mem.eql(u8, value, "claude-code")) {
                transcript_format = .claude_code;
            } else if (std.mem.eql(u8, value, "codex")) {
                transcript_format = .codex;
            } else if (std.mem.eql(u8, value, "qwen-code")) {
                transcript_format = .qwen_code;
            } else if (std.mem.eql(u8, value, "kimi-code")) {
                transcript_format = .kimi_code;
            } else {
                writeStderrFmt(alloc, "walker: search: --transcript-format: invalid value {s}; expected claude-code|codex|qwen-code|kimi-code\n", .{value});
                std.process.exit(2);
            }
        } else if (std.mem.eql(u8, arg, "--projects-root")) {
            projects_root = main.grab(raw, &i, "--projects-root");
        } else if (std.mem.eql(u8, arg, "--extra-projects-root")) {
            try extra_roots.append(alloc, main.grab(raw, &i, "--extra-projects-root"));
        } else if (std.mem.eql(u8, arg, "--archive-root")) {
            try archive_roots.append(alloc, main.grab(raw, &i, "--archive-root"));
        } else if (std.mem.eql(u8, arg, "--no-config")) {
            read_config = false;
        } else if (std.mem.eql(u8, arg, "--now")) {
            now_override = std.fmt.parseFloat(f64, main.grab(raw, &i, "--now")) catch {
                writeStderrFmt(alloc, "walker: search: --now: invalid value\n", .{});
                std.process.exit(2);
            };
        } else if (std.mem.startsWith(u8, arg, "--")) {
            writeStderrFmt(alloc, "walker: search: unknown flag: {s}\n", .{arg});
            std.process.exit(2);
        } else {
            if (pattern != null) {
                writeStderrFmt(alloc, "walker: search: unexpected positional argument: {s}\n", .{arg});
                std.process.exit(2);
            }
            pattern = arg;
        }
    }

    // Missing and empty positionals share one diagnostic block: the two
    // previously-identical blocks were ICF-merged by the compiler, which
    // attributed all hits to one of them and garbled line coverage.
    const pat = pattern orelse "";
    if (pat.len == 0) {
        writeStderrFmt(alloc, "walker: search: pattern must be non-empty\n", .{});
        std.process.exit(2);
    }
    if (cwd != null and any_cwd_explicit) {
        writeStderrFmt(alloc, "walker: search: --cwd and --any-cwd are mutually exclusive\n", .{});
        std.process.exit(2);
    }

    var cwd_filter: ?CwdFilter = null;
    if (cwd) |value| {
        var diagnostic: []const u8 = "";
        cwd_filter = CwdFilter.parse(alloc, value, currentDirectory(alloc), &diagnostic) catch |err| switch (err) {
            error.OutOfMemory => return err,
            error.Unreadable => {
                writeStderrFmt(alloc, "walker: search: --cwd: {s}\n", .{diagnostic});
                std.process.exit(2);
            },
        };
    }

    const now: f64 = now_override orelse main.nowUnix();

    var since: ?f64 = null;
    if (since_raw) |s| {
        since = parseTimeArg(s, now) catch {
            writeStderrFmt(alloc, "walker: search: bad time: --since={s}\n", .{s});
            std.process.exit(2);
        };
    }
    var until: ?f64 = null;
    if (until_raw) |s| {
        until = parseTimeArg(s, now) catch {
            writeStderrFmt(alloc, "walker: search: bad time: --until={s}\n", .{s});
            std.process.exit(2);
        };
    }

    return SearchArgs{
        .pattern = pat,
        .regex = regex,
        .case_sensitive = case_sensitive,
        .role = role,
        .since = since,
        .until = until,
        .cwd = cwd_filter,
        .context = context,
        .limit = limit,
        .count_only = count_only,
        .include_tool_blocks = include_tool_blocks,
        .include_queue_ops = include_queue_ops,
        .format = format,
        .snippet_chars = snippet_chars,
        .transcript_format = transcript_format,
        .projects_root = projects_root,
        .extra_roots = try extra_roots.toOwnedSlice(alloc),
        .archive_roots = try archive_roots.toOwnedSlice(alloc),
        .read_config = read_config,
        .now_unix = now,
    };
}

fn parseTimeArg(s: []const u8, now: f64) !f64 {
    const trimmed = std.mem.trim(u8, s, " \t\r\n");
    if (trimmed.len == 0) return error.Empty;
    const last = trimmed[trimmed.len - 1];
    const mult: f64 = switch (last) {
        'd' => 86400.0,
        'h' => 3600.0,
        'm' => 60.0,
        's' => 1.0,
        else => 0.0,
    };
    if (mult > 0.0) {
        const head = trimmed[0 .. trimmed.len - 1];
        if (head.len > 0 and isNumeric(head)) {
            const n = try std.fmt.parseFloat(f64, head);
            return now - n * mult;
        }
    }
    return main.parseTs(trimmed);
}

fn isNumeric(s: []const u8) bool {
    for (s) |c| {
        if (c != '.' and (c < '0' or c > '9')) return false;
    }
    return true;
}

fn writeStderrFmt(alloc: Allocator, comptime fmt: []const u8, args: anytype) void {
    const buf = std.fmt.allocPrint(alloc, fmt, args) catch return;
    defer alloc.free(buf);
    main.writeStderr(buf);
}

// ─── Minimal regex / literal matcher ─────────────────────────────────────────
//
// Compile pattern to top-level alternation branches of Items (Atom + Quantifier)
// with an optional leading `(?m)` multiline flag. Match is a simple backtracking
// walker supporting anchors (`^`/`$`), top-level alternation (`|`), leading
// `(?m)`, character classes, escapes, and `*`/`+`/`?`; does NOT implement
// grouping `(...)`, bounded repetition `{m,n}`, or lookaround/backreferences.

const Class = enum { digit, non_digit, word, non_word, space, non_space };

const CharClass = struct {
    negated: bool,
    // Bitset of 256 bits indicating which bytes are in the class.
    bits: [32]u8 = @splat(0),

    fn set(self: *CharClass, b: u8) void {
        self.bits[b / 8] |= @as(u8, 1) << @intCast(b % 8);
    }
    fn contains(self: CharClass, b: u8) bool {
        const inSet = (self.bits[b / 8] >> @intCast(b % 8)) & 1 != 0;
        return if (self.negated) !inSet else inSet;
    }
};

const Atom = union(enum) {
    char: u8,
    dot,
    class_escape: Class,
    class_set: CharClass,
};

const Quant = enum { one, opt, star, plus };

const Item = union(enum) {
    anchor_start,
    anchor_end,
    match: struct {
        atom: Atom,
        quant: Quant,
    },
};

const Program = struct {
    branches: [][]Item,
    multiline: bool,
    alloc: Allocator,

    fn deinit(self: *Program) void {
        for (self.branches) |branch| self.alloc.free(branch);
        self.alloc.free(self.branches);
    }
};

const Pattern = struct {
    // The literal mode keeps the lowercased needle for case-insensitive scan.
    mode: enum { literal, regex },
    literal_needle: []const u8, // owned when case_insensitive (lowercased)
    case_sensitive: bool,
    program: ?Program,
    alloc: Allocator,

    fn deinit(self: *Pattern) void {
        if (self.mode == .literal and !self.case_sensitive) {
            self.alloc.free(self.literal_needle);
        }
        if (self.program) |*p| p.deinit();
    }
};

fn compilePattern(alloc: Allocator, raw_pattern: []const u8, regex_mode: bool, case_sensitive: bool) !Pattern {
    if (!regex_mode) {
        if (case_sensitive) {
            return Pattern{
                .mode = .literal,
                .literal_needle = raw_pattern,
                .case_sensitive = true,
                .program = null,
                .alloc = alloc,
            };
        }
        const lower = try alloc.alloc(u8, raw_pattern.len);
        for (raw_pattern, 0..) |c, k| lower[k] = std.ascii.toLower(c);
        return Pattern{
            .mode = .literal,
            .literal_needle = lower,
            .case_sensitive = false,
            .program = null,
            .alloc = alloc,
        };
    }
    const prog = try compileRegex(alloc, raw_pattern, case_sensitive);
    return Pattern{
        .mode = .regex,
        .literal_needle = &.{},
        .case_sensitive = case_sensitive,
        .program = prog,
        .alloc = alloc,
    };
}

fn compileRegex(alloc: Allocator, raw_src: []const u8, case_sensitive: bool) !Program {
    var multiline = false;
    var src = raw_src;
    if (std.mem.startsWith(u8, src, "(?m)")) {
        multiline = true;
        src = src[4..];
    }

    var branches: std.ArrayList([]Item) = .empty;
    errdefer {
        for (branches.items) |branch| alloc.free(branch);
        branches.deinit(alloc);
    }
    var items: std.ArrayList(Item) = .empty;
    errdefer items.deinit(alloc);

    var i: usize = 0;
    while (i < src.len) {
        var atom: Atom = undefined;
        const c = src[i];
        if (c == '|') {
            try branches.append(alloc, try items.toOwnedSlice(alloc));
            i += 1;
            continue;
        } else if (c == '\\') {
            if (i + 1 >= src.len) return error.BadEscape;
            const esc = src[i + 1];
            switch (esc) {
                'd' => atom = .{ .class_escape = .digit },
                'D' => atom = .{ .class_escape = .non_digit },
                'w' => atom = .{ .class_escape = .word },
                'W' => atom = .{ .class_escape = .non_word },
                's' => atom = .{ .class_escape = .space },
                'S' => atom = .{ .class_escape = .non_space },
                'n' => atom = .{ .char = '\n' },
                't' => atom = .{ .char = '\t' },
                'r' => atom = .{ .char = '\r' },
                else => atom = .{ .char = if (case_sensitive) esc else std.ascii.toLower(esc) },
            }
            i += 2;
        } else if (c == '.') {
            atom = .dot;
            i += 1;
        } else if (c == '^' or c == '$') {
            i += 1;
            if (i < src.len and (src[i] == '*' or src[i] == '+' or src[i] == '?')) {
                return error.UnsupportedMetachar;
            }
            try items.append(alloc, if (c == '^') .anchor_start else .anchor_end);
            continue;
        } else if (c == '(' or c == ')' or c == '{' or c == '}') {
            // Grouping and bounded repetition are not supported by this
            // hand-rolled engine; reject with exit 2 in run().
            return error.UnsupportedMetachar;
        } else if (c == '[') {
            var cls = CharClass{ .negated = false };
            i += 1;
            if (i < src.len and src[i] == '^') {
                cls.negated = true;
                i += 1;
            }
            while (i < src.len and src[i] != ']') {
                var lo: u8 = src[i];
                if (lo == '\\' and i + 1 < src.len) {
                    lo = switch (src[i + 1]) {
                        'n' => '\n',
                        't' => '\t',
                        'r' => '\r',
                        else => src[i + 1],
                    };
                    i += 2;
                } else {
                    i += 1;
                }
                if (i + 1 < src.len and src[i] == '-' and src[i + 1] != ']') {
                    var hi: u8 = src[i + 1];
                    i += 2;
                    if (hi == '\\' and i < src.len) {
                        hi = src[i];
                        i += 1;
                    }
                    var b = lo;
                    while (true) : (b += 1) {
                        if (case_sensitive) {
                            cls.set(b);
                        } else {
                            cls.set(std.ascii.toLower(b));
                            cls.set(std.ascii.toUpper(b));
                        }
                        if (b == hi) break;
                    }
                } else {
                    if (case_sensitive) {
                        cls.set(lo);
                    } else {
                        cls.set(std.ascii.toLower(lo));
                        cls.set(std.ascii.toUpper(lo));
                    }
                }
            }
            if (i >= src.len) return error.UnclosedClass;
            i += 1; // skip ']'
            atom = .{ .class_set = cls };
        } else {
            atom = .{ .char = if (case_sensitive) c else std.ascii.toLower(c) };
            i += 1;
        }

        var q: Quant = .one;
        if (i < src.len) {
            switch (src[i]) {
                '*' => {
                    q = .star;
                    i += 1;
                },
                '+' => {
                    q = .plus;
                    i += 1;
                },
                '?' => {
                    q = .opt;
                    i += 1;
                },
                else => {},
            }
        }
        try items.append(alloc, .{ .match = .{ .atom = atom, .quant = q } });
    }
    try branches.append(alloc, try items.toOwnedSlice(alloc));
    return Program{
        .branches = try branches.toOwnedSlice(alloc),
        .multiline = multiline,
        .alloc = alloc,
    };
}

fn atomMatch(atom: Atom, b: u8, case_sensitive: bool) bool {
    return switch (atom) {
        .char => |cc| if (case_sensitive) (b == cc) else (std.ascii.toLower(b) == cc),
        .dot => b != '\n',
        .class_escape => |cls| switch (cls) {
            .digit => b >= '0' and b <= '9',
            .non_digit => !(b >= '0' and b <= '9'),
            .word => (b >= 'a' and b <= 'z') or (b >= 'A' and b <= 'Z') or (b >= '0' and b <= '9') or b == '_',
            .non_word => !((b >= 'a' and b <= 'z') or (b >= 'A' and b <= 'Z') or (b >= '0' and b <= '9') or b == '_'),
            .space => b == ' ' or b == '\t' or b == '\n' or b == '\r' or b == 0x0B or b == 0x0C,
            .non_space => !(b == ' ' or b == '\t' or b == '\n' or b == '\r' or b == 0x0B or b == 0x0C),
        },
        .class_set => |cls| cls.contains(b),
    };
}

// Try to match items[idx..] at text[pos..]. Returns end position on success,
// null on failure. Greedy quantifiers backtrack one byte at a time.
fn matchHere(items: []const Item, idx: usize, text: []const u8, pos: usize, case_sensitive: bool, multiline: bool) ?usize {
    if (idx == items.len) return pos;
    switch (items[idx]) {
        .anchor_start => {
            const ok = pos == 0 or (multiline and text[pos - 1] == '\n');
            if (!ok) return null;
            return matchHere(items, idx + 1, text, pos, case_sensitive, multiline);
        },
        .anchor_end => {
            const ok = pos == text.len or (multiline and text[pos] == '\n');
            if (!ok) return null;
            return matchHere(items, idx + 1, text, pos, case_sensitive, multiline);
        },
        .match => |it| switch (it.quant) {
            .one => {
                if (pos >= text.len) return null;
                if (!atomMatch(it.atom, text[pos], case_sensitive)) return null;
                return matchHere(items, idx + 1, text, pos + 1, case_sensitive, multiline);
            },
            .opt => {
                if (pos < text.len and atomMatch(it.atom, text[pos], case_sensitive)) {
                    if (matchHere(items, idx + 1, text, pos + 1, case_sensitive, multiline)) |e| return e;
                }
                return matchHere(items, idx + 1, text, pos, case_sensitive, multiline);
            },
            .star => {
                var end = pos;
                while (end < text.len and atomMatch(it.atom, text[end], case_sensitive)) end += 1;
                while (true) {
                    if (matchHere(items, idx + 1, text, end, case_sensitive, multiline)) |e| return e;
                    if (end == pos) return null;
                    end -= 1;
                }
            },
            .plus => {
                var end = pos;
                while (end < text.len and atomMatch(it.atom, text[end], case_sensitive)) end += 1;
                if (end == pos) return null;
                while (true) {
                    if (matchHere(items, idx + 1, text, end, case_sensitive, multiline)) |e| return e;
                    if (end == pos + 1) return null;
                    end -= 1;
                }
            },
        },
    }
}

// Find all non-overlapping matches of `pattern` in `text`. Empty matches are
// handled by advancing one byte to avoid infinite loops.
fn findAllMatches(alloc: Allocator, pattern: *const Pattern, text: []const u8) ![][2]usize {
    // alloc is arena-backed at every call site; an error path reclaims the
    // list at arena deinit, so no errdefer cleanup is needed.
    var out: std.ArrayList([2]usize) = .empty;

    if (pattern.mode == .literal) {
        const needle = pattern.literal_needle;
        if (needle.len == 0) return out.toOwnedSlice(alloc);
        var i: usize = 0;
        while (i + needle.len <= text.len) {
            const ok = blk: {
                if (pattern.case_sensitive) {
                    break :blk std.mem.eql(u8, text[i .. i + needle.len], needle);
                } else {
                    var k: usize = 0;
                    while (k < needle.len) : (k += 1) {
                        if (std.ascii.toLower(text[i + k]) != needle[k]) break :blk false;
                    }
                    break :blk true;
                }
            };
            if (ok) {
                try out.append(alloc, .{ i, i + needle.len });
                i += needle.len;
            } else {
                i += 1;
            }
        }
        return out.toOwnedSlice(alloc);
    }

    const prog = pattern.program orelse return out.toOwnedSlice(alloc);
    var pos: usize = 0;
    while (pos <= text.len) {
        var matched_end: ?usize = null;
        for (prog.branches) |branch| {
            if (matchHere(branch, 0, text, pos, pattern.case_sensitive, prog.multiline)) |end_pos| {
                matched_end = end_pos;
                break;
            }
        }
        if (matched_end) |end_pos| {
            try out.append(alloc, .{ pos, end_pos });
            pos = if (end_pos == pos) end_pos + 1 else end_pos;
        } else {
            pos += 1;
        }
    }
    return out.toOwnedSlice(alloc);
}

// ─── JSON output buffer ──────────────────────────────────────────────────────

const Buf = struct {
    list: std.ArrayList(u8) = .empty,
    alloc: Allocator,

    fn appendStr(self: *Buf, s: []const u8) !void {
        try self.list.appendSlice(self.alloc, s);
    }
    fn appendByte(self: *Buf, b: u8) !void {
        try self.list.append(self.alloc, b);
    }
    fn appendFmt(self: *Buf, comptime fmt: []const u8, args: anytype) !void {
        var tmp: [128]u8 = undefined;
        if (std.fmt.bufPrint(&tmp, fmt, args)) |n| {
            try self.list.appendSlice(self.alloc, n);
        } else |_| {
            // Line exceeds the stack buffer (long pretty context/snippet
            // lines): format on the heap instead of silently dropping it.
            const heap = try std.fmt.allocPrint(self.alloc, fmt, args);
            defer self.alloc.free(heap);
            try self.list.appendSlice(self.alloc, heap);
        }
    }
    fn items(self: *const Buf) []const u8 {
        return self.list.items;
    }
};

fn writeJsonString(w: *Buf, s: []const u8) !void {
    try w.appendStr("\"");
    var i: usize = 0;
    while (i < s.len) : (i += 1) {
        const c = s[i];
        switch (c) {
            '"' => try w.appendStr("\\\""),
            '\\' => try w.appendStr("\\\\"),
            '\n' => try w.appendStr("\\n"),
            '\r' => try w.appendStr("\\r"),
            '\t' => try w.appendStr("\\t"),
            8 => try w.appendStr("\\b"),
            12 => try w.appendStr("\\f"),
            else => {
                if (c < 0x20) {
                    try w.appendFmt("\\u{x:0>4}", .{c});
                } else {
                    try w.appendByte(c);
                }
            },
        }
    }
    try w.appendStr("\"");
}

// Echo a JSON value via Scanner tokens into `buf`. Used for tool_use.input
// which the reference impls dump verbatim with include-tool-blocks. Number
// formatting mirrors the prior `writeJsonValue`: integers raw, floats
// reformatted through `{d}` so `1e3` becomes `1000` (matches the
// parseFromSlice round-trip).
fn dumpValueAsJson(scanner: *std.json.Scanner, alloc: Allocator) ![]u8 {
    var buf: std.ArrayList(u8) = .empty;
    try dumpValueInto(scanner, alloc, &buf);
    return buf.toOwnedSlice(alloc);
}

fn dumpValueInto(scanner: *std.json.Scanner, alloc: Allocator, buf: *std.ArrayList(u8)) !void {
    const peek = try scanner.peekNextTokenType();
    switch (peek) {
        .object_begin => {
            _ = try scanner.next();
            try buf.append(alloc, '{');
            var first = true;
            while (true) {
                const kt = try scanner.nextAlloc(alloc, .alloc_if_needed);
                const key: []const u8 = switch (kt) {
                    .object_end => break,
                    .string => |s| s,
                    .allocated_string => |s| s,
                    else => return error.UnexpectedToken,
                };
                if (!first) try buf.append(alloc, ',');
                first = false;
                try writeJsonStringInto(buf, alloc, key);
                try buf.append(alloc, ':');
                try dumpValueInto(scanner, alloc, buf);
            }
            try buf.append(alloc, '}');
        },
        .array_begin => {
            _ = try scanner.next();
            try buf.append(alloc, '[');
            var first = true;
            while (true) {
                const ep = try scanner.peekNextTokenType();
                if (ep == .array_end) {
                    _ = try scanner.next();
                    break;
                }
                if (!first) try buf.append(alloc, ',');
                first = false;
                try dumpValueInto(scanner, alloc, buf);
            }
            try buf.append(alloc, ']');
        },
        .string => {
            const t = try scanner.nextAlloc(alloc, .alloc_if_needed);
            const s: []const u8 = switch (t) {
                .string => |x| x,
                .allocated_string => |x| x,
                else => return error.UnexpectedToken,
            };
            try writeJsonStringInto(buf, alloc, s);
        },
        .number => {
            const t = try scanner.nextAlloc(alloc, .alloc_if_needed);
            const s: []const u8 = switch (t) {
                .number => |x| x,
                .allocated_number => |x| x,
                else => return error.UnexpectedToken,
            };
            if (std.fmt.parseInt(i64, s, 10)) |_| {
                try buf.appendSlice(alloc, s);
            } else |_| {
                if (std.fmt.parseFloat(f64, s)) |f| {
                    const fmt = try std.fmt.allocPrint(alloc, "{d}", .{f});
                    try buf.appendSlice(alloc, fmt);
                } else |_| {
                    try buf.appendSlice(alloc, s);
                }
            }
        },
        .true => {
            _ = try scanner.next();
            try buf.appendSlice(alloc, "true");
        },
        .false => {
            _ = try scanner.next();
            try buf.appendSlice(alloc, "false");
        },
        .null => {
            _ = try scanner.next();
            try buf.appendSlice(alloc, "null");
        },
        else => return error.UnexpectedToken,
    }
}

fn writeJsonStringInto(buf: *std.ArrayList(u8), alloc: Allocator, s: []const u8) !void {
    try buf.append(alloc, '"');
    var i: usize = 0;
    while (i < s.len) : (i += 1) {
        const c = s[i];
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

// ─── Per-file scan ───────────────────────────────────────────────────────────

const ScanMessage = struct {
    line_number: u32,
    timestamp: ?f64,
    timestamp_str: []const u8, // owned
    role: []const u8, // owned
    text_default: []const u8, // owned
    text_with_tools: []const u8, // owned
    is_only_tool_blocks: bool,
};

fn scanFile(
    alloc: Allocator,
    path: []const u8,
    transcript_format: walker_roots.TranscriptFormat,
    include_queue_ops: bool,
) ![]ScanMessage {
    const data = main.readEntireFile(alloc, path) catch return alloc.alloc(ScanMessage, 0);
    // Don't free `data`: slices into it (timestamp_str, role) live on in the
    // returned ScanMessages until the arena reclaims them. With an arena
    // allocator `alloc.free` is a no-op anyway, but dropping the defer makes
    // the lifetime story explicit.

    var out: std.ArrayList(ScanMessage) = .empty;

    var idx: u32 = 0;
    var iter = std.mem.splitScalar(u8, data, '\n');
    while (iter.next()) |raw| {
        idx += 1;
        const line = std.mem.trim(u8, raw, " \t\r\n");
        if (line.len == 0) continue;

        // A malformed line is skipped, never the whole file (SPEC: malformed
        // JSONL lines are skipped) -- propagating the parse error here used
        // to abandon every line of the file, hits included.
        const message = if (transcript_format == .codex)
            parseCodexScanMessage(alloc, line, idx) catch null
        else if (transcript_format == .qwen_code)
            parseQwenScanMessage(alloc, line, idx) catch null
        else if (transcript_format == .kimi_code)
            parseKimiScanMessage(alloc, line, idx) catch null
        else
            parseScanMessage(alloc, line, idx, include_queue_ops) catch null;
        if (message) |m| {
            try out.append(alloc, m);
        }
    }
    return out.toOwnedSlice(alloc);
}

const KIMI_MAX_EPOCH_MS: i64 = 253_402_300_799_999;

fn formatEpochMsRfc3339(alloc: Allocator, ms: i64) ![]const u8 {
    const total_secs = @divTrunc(ms, 1000);
    const millis: u64 = @intCast(@rem(ms, 1000));
    const days = @divTrunc(total_secs, 86_400);
    const rem = @rem(total_secs, 86_400);
    const hour: u64 = @intCast(@divTrunc(rem, 3600));
    const minute: u64 = @intCast(@divTrunc(@rem(rem, 3600), 60));
    const second: u64 = @intCast(@rem(rem, 60));
    const z = days + 719_468;
    const era = @divTrunc(z, 146_097);
    const doe = z - era * 146_097;
    const yoe = @divTrunc(doe - @divTrunc(doe, 1460) + @divTrunc(doe, 36_524) - @divTrunc(doe, 146_096), 365);
    var year = yoe + era * 400;
    const doy = doe - (365 * yoe + @divTrunc(yoe, 4) - @divTrunc(yoe, 100));
    const mp = @divTrunc(5 * doy + 2, 153);
    const day: u64 = @intCast(doy - @divTrunc(153 * mp + 2, 5) + 1);
    const month: u64 = @intCast(if (mp < 10) mp + 3 else mp - 9);
    if (month <= 2) year += 1;
    const yr: u64 = @intCast(year);
    return std.fmt.allocPrint(alloc, "{d:0>4}-{d:0>2}-{d:0>2}T{d:0>2}:{d:0>2}:{d:0>2}.{d:0>3}Z", .{ yr, month, day, hour, minute, second, millis });
}

fn jsonValueToEpochMs(val: std.json.Value) ?i64 {
    return switch (val) {
        .integer => |i| if (i >= 0 and i <= KIMI_MAX_EPOCH_MS) i else null,
        .float => |f| if (std.math.isFinite(f) and f >= 0.0 and f <= @as(f64, @floatFromInt(KIMI_MAX_EPOCH_MS))) @intFromFloat(@round(f)) else null,
        else => null,
    };
}

fn parseKimiStateTimestamp(alloc: Allocator, val: std.json.Value) !?[]const u8 {
    if (jsonValueToEpochMs(val)) |ms| {
        return try formatEpochMsRfc3339(alloc, ms);
    }
    const text = switch (val) {
        .string => |s| s,
        else => return null,
    };
    const secs = main.parseTs(text) catch return null;
    if (!std.math.isFinite(secs) or secs < 0.0) return null;
    const ms: i64 = @intFromFloat(@round(secs * 1000.0));
    if (ms < 0 or ms > KIMI_MAX_EPOCH_MS) return null;
    return try formatEpochMsRfc3339(alloc, ms);
}

fn parseKimiScanMessage(alloc: Allocator, line: []const u8, idx: u32) !?ScanMessage {
    var parsed = try std.json.parseFromSlice(std.json.Value, alloc, line, .{});
    defer parsed.deinit();
    const object = switch (parsed.value) {
        .object => |value| value,
        else => return null,
    };
    const kind = switch (object.get("type") orelse return null) {
        .string => |value| value,
        else => return null,
    };
    var role: []const u8 = "";
    var joined: []const u8 = "";
    if (std.mem.eql(u8, kind, "context.append_message")) {
        const message = switch (object.get("message") orelse return null) {
            .object => |value| value,
            else => return null,
        };
        const msg_role = switch (message.get("role") orelse return null) {
            .string => |value| value,
            else => return null,
        };
        if (!std.mem.eql(u8, msg_role, "user")) return null;
        if (message.get("origin")) |origin_val| {
            const origin = switch (origin_val) {
                .object => |value| value,
                else => return null,
            };
            const origin_kind = switch (origin.get("kind") orelse return null) {
                .string => |value| value,
                else => return null,
            };
            if (!std.mem.eql(u8, origin_kind, "user")) return null;
        }
        const content = message.get("content") orelse return null;
        switch (content) {
            .string => |s| {
                if (s.len == 0) return null;
                joined = try alloc.dupe(u8, s);
            },
            .array => |arr| {
                var text: std.ArrayList(u8) = .empty;
                var accepted = false;
                for (arr.items) |block| {
                    const obj = switch (block) {
                        .object => |value| value,
                        else => continue,
                    };
                    const btype = switch (obj.get("type") orelse continue) {
                        .string => |value| value,
                        else => continue,
                    };
                    if (!std.mem.eql(u8, btype, "text")) continue;
                    const part_text = switch (obj.get("text") orelse continue) {
                        .string => |value| value,
                        else => continue,
                    };
                    if (accepted) try text.append(alloc, '\n');
                    try text.appendSlice(alloc, part_text);
                    accepted = true;
                }
                if (text.items.len == 0) return null;
                joined = try text.toOwnedSlice(alloc);
            },
            else => return null,
        }
        role = "user";
    } else if (std.mem.eql(u8, kind, "context.append_loop_event")) {
        const event = switch (object.get("event") orelse return null) {
            .object => |value| value,
            else => return null,
        };
        const etype = switch (event.get("type") orelse return null) {
            .string => |value| value,
            else => return null,
        };
        if (!std.mem.eql(u8, etype, "content.part")) return null;
        const part = switch (event.get("part") orelse return null) {
            .object => |value| value,
            else => return null,
        };
        const ptype = switch (part.get("type") orelse return null) {
            .string => |value| value,
            else => return null,
        };
        if (!std.mem.eql(u8, ptype, "text")) return null;
        const part_text = switch (part.get("text") orelse return null) {
            .string => |value| value,
            else => return null,
        };
        if (part_text.len == 0) return null;
        role = "assistant";
        joined = try alloc.dupe(u8, part_text);
    } else {
        return null;
    }
    var ts: ?f64 = null;
    var ts_str: []const u8 = "";
    if (object.get("time")) |time_val| {
        if (jsonValueToEpochMs(time_val)) |ms| {
            ts = @as(f64, @floatFromInt(ms)) / 1000.0;
            ts_str = try formatEpochMsRfc3339(alloc, ms);
        }
    }
    return .{
        .line_number = idx,
        .timestamp = ts,
        .timestamp_str = ts_str,
        .role = role,
        .text_default = joined,
        .text_with_tools = joined,
        .is_only_tool_blocks = false,
    };
}

/// Normalize Qwen prose parts, omitting reasoning and tool-result records.
fn parseQwenScanMessage(alloc: Allocator, line: []const u8, idx: u32) !?ScanMessage {
    var parsed = try std.json.parseFromSlice(std.json.Value, alloc, line, .{});
    defer parsed.deinit();
    const object = switch (parsed.value) {
        .object => |value| value,
        else => return null,
    };
    const kind = switch (object.get("type") orelse return null) {
        .string => |value| value,
        else => return null,
    };
    const message = switch (object.get("message") orelse return null) {
        .object => |value| value,
        else => return null,
    };
    const message_role = switch (message.get("role") orelse return null) {
        .string => |value| value,
        else => return null,
    };
    const role: []const u8 = if (std.mem.eql(u8, kind, "user") and std.mem.eql(u8, message_role, "user")) "user" else if (std.mem.eql(u8, kind, "assistant") and std.mem.eql(u8, message_role, "model")) "assistant" else return null;
    const parts = switch (message.get("parts") orelse return null) {
        .array => |value| value,
        else => return null,
    };
    var text: std.ArrayList(u8) = .empty;
    var accepted = false;
    for (parts.items) |part| {
        const part_object = switch (part) {
            .object => |value| value,
            else => continue,
        };
        if (part_object.get("thought")) |thought| {
            if (thought == .bool and thought.bool) continue;
        }
        const part_text = switch (part_object.get("text") orelse continue) {
            .string => |value| value,
            else => continue,
        };
        if (accepted) try text.append(alloc, '\n');
        try text.appendSlice(alloc, part_text);
        accepted = true;
    }
    if (text.items.len == 0) return null;
    const timestamp_value = object.get("timestamp") orelse .null;
    const timestamp = try alloc.dupe(u8, switch (timestamp_value) {
        .string => |value| value,
        else => "",
    });
    const joined = try text.toOwnedSlice(alloc);
    return .{ .line_number = idx, .timestamp = if (timestamp.len == 0) null else main.parseTs(timestamp) catch null, .timestamp_str = timestamp, .role = role, .text_default = joined, .text_with_tools = joined, .is_only_tool_blocks = false };
}

/// Parse legacy event_msg and canonical response_item Codex messages.
fn parseCodexScanMessage(alloc: Allocator, line: []const u8, idx: u32) !?ScanMessage {
    var parsed = try std.json.parseFromSlice(std.json.Value, alloc, line, .{});
    defer parsed.deinit();
    const object = switch (parsed.value) {
        .object => |value| value,
        else => return null,
    };
    const entry_type = switch (object.get("type") orelse return null) {
        .string => |value| value,
        else => return null,
    };
    const payload = switch (object.get("payload") orelse return null) {
        .object => |value| value,
        else => return null,
    };
    var role: []const u8 = undefined;
    var text: []const u8 = undefined;
    if (std.mem.eql(u8, entry_type, "event_msg")) {
        const event_type = switch (payload.get("type") orelse return null) {
            .string => |value| value,
            else => return null,
        };
        role = if (std.mem.eql(u8, event_type, "user_message"))
            "user"
        else if (std.mem.eql(u8, event_type, "agent_message"))
            "assistant"
        else
            return null;
        const message = switch (payload.get("message") orelse return null) {
            .string => |value| value,
            else => return null,
        };
        text = try alloc.dupe(u8, message);
    } else if (std.mem.eql(u8, entry_type, "response_item")) {
        const payload_type = switch (payload.get("type") orelse return null) {
            .string => |value| value,
            else => return null,
        };
        if (!std.mem.eql(u8, payload_type, "message")) return null;
        const payload_role = switch (payload.get("role") orelse return null) {
            .string => |value| value,
            else => return null,
        };
        const expected_block_type = if (std.mem.eql(u8, payload_role, "user")) blk: {
            role = "user";
            break :blk "input_text";
        } else if (std.mem.eql(u8, payload_role, "assistant")) blk: {
            role = "assistant";
            break :blk "output_text";
        } else {
            return null;
        };
        const content = switch (payload.get("content") orelse return null) {
            .array => |value| value,
            else => return null,
        };
        // alloc is arena-backed; an error path reclaims the list at arena
        // deinit, so no errdefer cleanup is needed.
        var parts: std.ArrayList(u8) = .empty;
        var accepted_block = false;
        for (content.items) |block| {
            const block_object = switch (block) {
                .object => |value| value,
                else => continue,
            };
            const block_type = switch (block_object.get("type") orelse continue) {
                .string => |value| value,
                else => continue,
            };
            if (!std.mem.eql(u8, block_type, expected_block_type)) continue;
            const block_text = switch (block_object.get("text") orelse continue) {
                .string => |value| value,
                else => continue,
            };
            if (accepted_block) try parts.append(alloc, '\n');
            try parts.appendSlice(alloc, block_text);
            accepted_block = true;
        }
        if (parts.items.len == 0) return null;
        text = try parts.toOwnedSlice(alloc);
    } else {
        return null;
    }
    const timestamp_string = if (object.get("timestamp")) |timestamp_value|
        switch (timestamp_value) {
            .string => |value| value,
            else => "",
        }
    else
        "";
    const timestamp = try alloc.dupe(u8, timestamp_string);
    return .{
        .line_number = idx,
        .timestamp = if (timestamp.len == 0) null else main.parseTs(timestamp) catch null,
        .timestamp_str = timestamp,
        .role = role,
        .text_default = text,
        .text_with_tools = text,
        .is_only_tool_blocks = false,
    };
}

/// Single-pass Scanner walk that produces both `text_default` and
/// `text_with_tools` plus the `is_only_tool_blocks` flag. Returns null when
/// the entry is missing the structural fields a hit requires (role,
/// content). Key order is not assumed -- both role and content are
/// collected eagerly inside the message walk.
fn parseScanMessage(alloc: Allocator, line: []const u8, idx: u32, include_queue_ops: bool) !?ScanMessage {
    var scanner = std.json.Scanner.initCompleteInput(alloc, line);
    defer scanner.deinit();

    if (!(try main.enterObject(&scanner))) return null;

    var ts_str: []const u8 = "";
    var ts: ?f64 = null;
    var role: ?[]const u8 = null;
    // Root-level fields used by queue-operation entries (no `message` object):
    // `type == "queue-operation"` plus a bare-string `content`. Captured during
    // the same key walk; key order is not assumed. Mirrors search.rs.
    var entry_type: ?[]const u8 = null;
    var root_content: ?[]const u8 = null;
    var have_content = false;
    var content_was_array = false;
    var total_blocks: usize = 0;
    var tool_blocks: usize = 0;
    var text_default: std.ArrayList(u8) = .empty;
    var text_with_tools: std.ArrayList(u8) = .empty;
    var text_default_first = true;
    var text_with_tools_first = true;

    while (true) {
        const key = (try main.parseObjectKey(&scanner, alloc)) orelse break;
        if (std.mem.eql(u8, key, "timestamp")) {
            const v = try main.parseStringValue(&scanner, alloc);
            if (v) |s| {
                if (s.len > 0) {
                    ts_str = s;
                    ts = main.parseTs(s) catch null;
                }
            }
        } else if (std.mem.eql(u8, key, "type")) {
            entry_type = try main.parseStringValue(&scanner, alloc);
        } else if (std.mem.eql(u8, key, "content")) {
            // Root-level content (queue-ops). Stored owned the same way role/
            // ts_str are; null when not a bare string (skipped by parseStringValue).
            root_content = try main.parseStringValue(&scanner, alloc);
        } else if (std.mem.eql(u8, key, "message")) {
            if (!(try main.enterObject(&scanner))) continue;
            while (true) {
                const mkey = (try main.parseObjectKey(&scanner, alloc)) orelse break;
                if (std.mem.eql(u8, mkey, "role")) {
                    role = try main.parseStringValue(&scanner, alloc);
                } else if (std.mem.eql(u8, mkey, "content")) {
                    have_content = true;
                    try walkContentSearch(
                        &scanner,
                        alloc,
                        &text_default,
                        &text_with_tools,
                        &text_default_first,
                        &text_with_tools_first,
                        &total_blocks,
                        &tool_blocks,
                        &content_was_array,
                    );
                } else {
                    try scanner.skipValue();
                }
            }
        } else {
            try scanner.skipValue();
        }
    }

    // Queue-operation entries have no `message`/`role`: the text lives in the
    // root-level `content` string. Only surfaced when --include-queue-ops is set;
    // content-bearing enqueue/popAll appear, empty remove/dequeue are dropped.
    // They count as role:user. Mirrors search.rs's scan_file branch.
    if (entry_type) |et| {
        if (std.mem.eql(u8, et, "queue-operation")) {
            if (!include_queue_ops) return null;
            const qtext = root_content orelse return null;
            if (qtext.len == 0) return null;
            return ScanMessage{
                .line_number = idx,
                .timestamp = ts,
                .timestamp_str = ts_str,
                .role = "user",
                .text_default = qtext,
                .text_with_tools = qtext,
                .is_only_tool_blocks = false,
            };
        }
    }

    const r = role orelse return null;
    if (r.len == 0) return null;
    if (!have_content) return null;

    // Matches isOnlyToolBlocks: array, non-empty, every block is tool_use|tool_result.
    const only_tool = content_was_array and total_blocks > 0 and total_blocks == tool_blocks;

    return ScanMessage{
        .line_number = idx,
        .timestamp = ts,
        .timestamp_str = ts_str,
        .role = r,
        .text_default = try text_default.toOwnedSlice(alloc),
        .text_with_tools = try text_with_tools.toOwnedSlice(alloc),
        .is_only_tool_blocks = only_tool,
    };
}

/// One-pass walk of `message.content`. Builds `text_default` (text blocks
/// only) and `text_with_tools` (text + tool_use.input + tool_result.content)
/// simultaneously, while counting blocks for the `is_only_tool_blocks`
/// flag. Each content-derived snippet appended is separated by "\n" from
/// the previous append into the same buf, matching the legacy
/// `extractText` behavior (including separating inner tool_result text
/// items individually rather than as one joined block).
fn walkContentSearch(
    scanner: *std.json.Scanner,
    alloc: Allocator,
    text_default: *std.ArrayList(u8),
    text_with_tools: *std.ArrayList(u8),
    text_default_first: *bool,
    text_with_tools_first: *bool,
    total_blocks: *usize,
    tool_blocks: *usize,
    content_was_array: *bool,
) !void {
    const peek = try scanner.peekNextTokenType();
    switch (peek) {
        .string => {
            // Bare-string content: extractText returned it directly for both
            // default and with-tools modes. Match that.
            if (try main.parseStringValue(scanner, alloc)) |s| {
                try text_default.appendSlice(alloc, s);
                text_default_first.* = false;
                try text_with_tools.appendSlice(alloc, s);
                text_with_tools_first.* = false;
            }
        },
        .array_begin => {
            content_was_array.* = true;
            _ = try scanner.next();
            while (true) {
                const bp = try scanner.peekNextTokenType();
                if (bp == .array_end) {
                    _ = try scanner.next();
                    break;
                }
                if (bp != .object_begin) {
                    try scanner.skipValue();
                    continue;
                }
                _ = try scanner.next();
                total_blocks.* += 1;

                var block_type: ?[]const u8 = null;
                var block_text: ?[]const u8 = null;
                var tool_use_input_serialized: ?[]u8 = null;
                var tool_result_string: ?[]const u8 = null;
                var tool_result_array_lines: std.ArrayList([]const u8) = .empty;

                while (true) {
                    const bkey = (try main.parseObjectKey(scanner, alloc)) orelse break;
                    if (std.mem.eql(u8, bkey, "type")) {
                        block_type = try main.parseStringValue(scanner, alloc);
                    } else if (std.mem.eql(u8, bkey, "text")) {
                        block_text = try main.parseStringValue(scanner, alloc);
                    } else if (std.mem.eql(u8, bkey, "input")) {
                        tool_use_input_serialized = try dumpValueAsJson(scanner, alloc);
                    } else if (std.mem.eql(u8, bkey, "content")) {
                        const cp = try scanner.peekNextTokenType();
                        if (cp == .string) {
                            tool_result_string = try main.parseStringValue(scanner, alloc);
                        } else if (cp == .array_begin) {
                            _ = try scanner.next();
                            while (true) {
                                const ip = try scanner.peekNextTokenType();
                                if (ip == .array_end) {
                                    _ = try scanner.next();
                                    break;
                                }
                                if (ip != .object_begin) {
                                    try scanner.skipValue();
                                    continue;
                                }
                                _ = try scanner.next();
                                var inner_type: ?[]const u8 = null;
                                var inner_text: ?[]const u8 = null;
                                while (true) {
                                    const ikey = (try main.parseObjectKey(scanner, alloc)) orelse break;
                                    if (std.mem.eql(u8, ikey, "type")) {
                                        inner_type = try main.parseStringValue(scanner, alloc);
                                    } else if (std.mem.eql(u8, ikey, "text")) {
                                        inner_text = try main.parseStringValue(scanner, alloc);
                                    } else {
                                        try scanner.skipValue();
                                    }
                                }
                                if (inner_type) |it| {
                                    if (std.mem.eql(u8, it, "text")) {
                                        if (inner_text) |t| {
                                            try tool_result_array_lines.append(alloc, t);
                                        }
                                    }
                                }
                            }
                        } else {
                            try scanner.skipValue();
                        }
                    } else {
                        try scanner.skipValue();
                    }
                }

                if (block_type) |bt| {
                    if (std.mem.eql(u8, bt, "text")) {
                        if (block_text) |txt| {
                            if (!text_default_first.*) try text_default.append(alloc, '\n');
                            text_default_first.* = false;
                            try text_default.appendSlice(alloc, txt);
                            if (!text_with_tools_first.*) try text_with_tools.append(alloc, '\n');
                            text_with_tools_first.* = false;
                            try text_with_tools.appendSlice(alloc, txt);
                        }
                    } else if (std.mem.eql(u8, bt, "tool_use")) {
                        tool_blocks.* += 1;
                        if (tool_use_input_serialized) |inp| {
                            if (!text_with_tools_first.*) try text_with_tools.append(alloc, '\n');
                            text_with_tools_first.* = false;
                            try text_with_tools.appendSlice(alloc, inp);
                        }
                    } else if (std.mem.eql(u8, bt, "tool_result")) {
                        tool_blocks.* += 1;
                        if (tool_result_string) |s| {
                            if (!text_with_tools_first.*) try text_with_tools.append(alloc, '\n');
                            text_with_tools_first.* = false;
                            try text_with_tools.appendSlice(alloc, s);
                        } else if (tool_result_array_lines.items.len > 0) {
                            for (tool_result_array_lines.items) |t| {
                                if (!text_with_tools_first.*) try text_with_tools.append(alloc, '\n');
                                text_with_tools_first.* = false;
                                try text_with_tools.appendSlice(alloc, t);
                            }
                        }
                    }
                }
            }
        },
        else => try scanner.skipValue(),
    }
}

// ─── --cwd paths ─────────────────────────────────────────────────────────────

/// A lexically normalized absolute directory in its own path syntax.
const Location = struct {
    windows: bool,
    root: []const u8,
    components: []const []const u8,

    fn key(self: Location, alloc: Allocator) ![]const u8 {
        const separator: []const u8 = if (self.windows) "\\" else "/";
        var out: std.ArrayList(u8) = .empty;
        try out.appendSlice(alloc, if (self.windows) "w|" else "p|");
        try out.appendSlice(alloc, self.root);
        try out.appendSlice(alloc, separator);
        for (self.components, 0..) |component, index| {
            if (index > 0) try out.appendSlice(alloc, separator);
            try out.appendSlice(alloc, component);
        }
        return out.toOwnedSlice(alloc);
    }
};

/// Windows paths fold case with this fixed rule set on every host: ASCII,
/// Latin-1, Latin Extended-A, basic Greek and Cyrillic simple lowercase pairs.
fn foldCodePoint(code: u21) u21 {
    return switch (code) {
        0x41...0x5A, 0xC0...0xD6, 0xD8...0xDE => code + 0x20,
        0x100...0x12F, 0x132...0x137, 0x14A...0x177 => code | 1,
        0x139...0x148, 0x179...0x17E => if (code % 2 == 1) code + 1 else code,
        0x178 => 0xFF,
        0x391...0x3A1, 0x3A3...0x3A9 => code + 0x20,
        0x400...0x40F => code + 0x50,
        0x410...0x42F => code + 0x20,
        else => code,
    };
}

fn foldWindows(alloc: Allocator, text: []const u8) ![]const u8 {
    var out: std.ArrayList(u8) = .empty;
    var index: usize = 0;
    while (index < text.len) {
        const length = std.unicode.utf8ByteSequenceLength(text[index]) catch 1;
        const end = index + length;
        const decoded = if (end <= text.len and length > 1) std.unicode.utf8Decode(text[index..end]) catch null else null;
        if (length == 1 or decoded == null) {
            const single = if (length == 1 and text[index] < 0x80) foldCodePoint(text[index]) else text[index];
            try out.append(alloc, @intCast(single));
            index += 1;
            continue;
        }
        var buffer: [4]u8 = undefined;
        const written = std.unicode.utf8Encode(foldCodePoint(decoded.?), &buffer) catch unreachable;
        try out.appendSlice(alloc, buffer[0..written]);
        index = end;
    }
    return out.toOwnedSlice(alloc);
}

fn splitComponents(alloc: Allocator, text: []const u8, windows: bool) ![]const []const u8 {
    var parts: std.ArrayList([]const u8) = .empty;
    var start: usize = 0;
    for (text, 0..) |character, index| {
        if (character == '/' or (windows and character == '\\')) {
            try parts.append(alloc, text[start..index]);
            start = index + 1;
        }
    }
    try parts.append(alloc, text[start..]);
    return parts.toOwnedSlice(alloc);
}

/// Drops empty and `.` components and applies `..` without climbing above the root.
fn makeLocation(alloc: Allocator, windows: bool, root: []const u8, components: []const []const u8) !Location {
    var kept: std.ArrayList([]const u8) = .empty;
    for (components) |component| {
        if (component.len == 0 or std.mem.eql(u8, component, ".")) continue;
        if (std.mem.eql(u8, component, "..")) {
            _ = kept.pop();
            continue;
        }
        try kept.append(alloc, if (windows) try foldWindows(alloc, component) else component);
    }
    return .{
        .windows = windows,
        .root = if (windows) try foldWindows(alloc, root) else root,
        .components = try kept.toOwnedSlice(alloc),
    };
}

fn isSeparator(character: u8) bool {
    return character == '/' or character == '\\';
}

fn uncLocation(alloc: Allocator, text: []const u8) !?Location {
    const rest = text[2..];
    if (rest.len > 0 and isSeparator(rest[0])) return null;
    var parts: std.ArrayList([]const u8) = .empty;
    for (try splitComponents(alloc, rest, true)) |part| {
        if (part.len > 0) try parts.append(alloc, part);
    }
    if (parts.items.len < 2) return null;
    const root = try std.fmt.allocPrint(alloc, "\\\\{s}\\{s}", .{ parts.items[0], parts.items[1] });
    return try makeLocation(alloc, true, root, parts.items[2..]);
}

const CwdError = error{ OutOfMemory, Unreadable };

fn unreadable(alloc: Allocator, diagnostic: *[]const u8, comptime format: []const u8, arguments: anytype) CwdError {
    diagnostic.* = std.fmt.allocPrint(alloc, format, arguments) catch return error.OutOfMemory;
    return error.Unreadable;
}

/// Every reading of an absolute path, or null for a relative path. The first
/// location is the literal reading; later ones are aliases: the Git Bash drive
/// spelling (`/c/...`) and the UNC reading of a leading `//`.
fn absoluteLocations(alloc: Allocator, text: []const u8, diagnostic: *[]const u8) CwdError!?[]Location {
    if (text.len >= 2 and std.ascii.isAlphabetic(text[0]) and text[1] == ':') {
        if (text.len == 2 or !isSeparator(text[2])) {
            return unreadable(alloc, diagnostic, "\"{s}\" names a drive without a directory; give the full path", .{text});
        }
        const single = try alloc.alloc(Location, 1);
        single[0] = try makeLocation(alloc, true, text[0..2], try splitComponents(alloc, text[3..], true));
        return single;
    }
    var readings: std.ArrayList(Location) = .empty;
    if (text.len > 0 and text[0] == '/') {
        const literal = try makeLocation(alloc, false, "", try splitComponents(alloc, text, false));
        try readings.append(alloc, literal);
        if (literal.components.len > 0) {
            const first = literal.components[0];
            if (first.len == 1 and std.ascii.isAlphabetic(first[0])) {
                const drive = try std.fmt.allocPrint(alloc, "{s}:", .{first});
                try readings.append(alloc, try makeLocation(alloc, true, drive, literal.components[1..]));
            }
        }
    }
    if (std.mem.startsWith(u8, text, "//") or std.mem.startsWith(u8, text, "\\\\")) {
        if (try uncLocation(alloc, text)) |unc| try readings.append(alloc, unc);
    }
    if (readings.items.len > 0) return try readings.toOwnedSlice(alloc);
    if (text.len > 0 and text[0] == '\\') {
        return unreadable(alloc, diagnostic, "\"{s}\" starts with a backslash but names no drive or UNC share", .{text});
    }
    return null;
}

fn isBlank(text: []const u8) bool {
    return std.mem.trim(u8, text, " \t\r\n\x0b\x0c").len == 0;
}

/// The directories a `--cwd` value names, as normalized comparison keys.
const CwdFilter = struct {
    spelling: []const u8,
    keys: []const []const u8,

    /// Relative values resolve against `invoking_directory` in that directory's
    /// own path syntax. Fails when the value cannot be read as a path.
    fn parse(alloc: Allocator, value: []const u8, invoking_directory: ?[]const u8, diagnostic: *[]const u8) CwdError!CwdFilter {
        if (isBlank(value)) return unreadable(alloc, diagnostic, "value must not be empty", .{});
        if (std.mem.indexOfScalar(u8, value, 0) != null) {
            return unreadable(alloc, diagnostic, "value must not contain a NUL character", .{});
        }
        var keys: std.ArrayList([]const u8) = .empty;
        if (try absoluteLocations(alloc, value, diagnostic)) |readings| {
            for (readings) |reading| try keys.append(alloc, try reading.key(alloc));
        } else {
            var base: ?Location = null;
            if (invoking_directory) |directory| {
                if (directory.len > 0) {
                    if (try absoluteLocations(alloc, directory, diagnostic)) |readings| base = readings[0];
                }
            }
            const anchor = base orelse return unreadable(alloc, diagnostic, "\"{s}\" is relative and the working directory is not an absolute path", .{value});
            var joined: std.ArrayList([]const u8) = .empty;
            try joined.appendSlice(alloc, anchor.components);
            try joined.appendSlice(alloc, try splitComponents(alloc, value, anchor.windows));
            const location = try makeLocation(alloc, anchor.windows, anchor.root, joined.items);
            try keys.append(alloc, try location.key(alloc));
        }
        return .{ .spelling = value, .keys = try keys.toOwnedSlice(alloc) };
    }

    /// True when a recorded directory, read literally, is one of the filter's
    /// directories. A recorded path that is not absolute never matches.
    fn matches(self: CwdFilter, alloc: Allocator, recorded: []const u8) bool {
        if (isBlank(recorded)) return false;
        var diagnostic: []const u8 = "";
        const readings = (absoluteLocations(alloc, recorded, &diagnostic) catch return false) orelse return false;
        const recorded_key = readings[0].key(alloc) catch return false;
        for (self.keys) |key| {
            if (std.mem.eql(u8, key, recorded_key)) return true;
        }
        return false;
    }
};

extern "kernel32" fn GetCurrentDirectoryW(nBufferLength: u32, lpBuffer: ?[*]u16) callconv(.winapi) u32;

fn currentDirectory(alloc: Allocator) ?[]const u8 {
    if (is_windows) {
        const needed = GetCurrentDirectoryW(0, null);
        if (needed == 0) return null;
        const wide = alloc.alloc(u16, needed) catch return null;
        const length = GetCurrentDirectoryW(needed, wide.ptr);
        if (length == 0 or length >= needed) return null;
        return std.unicode.utf16LeToUtf8Alloc(alloc, wide[0..length]) catch null;
    }
    var buffer: [std.fs.max_path_bytes]u8 = undefined;
    if (is_darwin) {
        const result = std.c.getcwd(&buffer, buffer.len) orelse return null;
        return alloc.dupe(u8, std.mem.sliceTo(@as([*:0]const u8, @ptrCast(result)), 0)) catch null;
    }
    const linux = main.platform.linux;
    const written = linux.getcwd(&buffer, buffer.len);
    const signed: isize = @bitCast(written);
    if (signed <= 0) return null;
    return alloc.dupe(u8, buffer[0 .. written - 1]) catch null;
}

fn rootReadable(alloc: Allocator, root: []const u8) bool {
    if (is_windows) {
        const platform = main.platform;
        const pattern = std.fmt.allocPrint(alloc, "{s}\\*", .{root}) catch return false;
        const wide = main.widePath(alloc, pattern) catch return false;
        var find_data: platform.WIN32_FIND_DATAW = undefined;
        const handle = platform.FindFirstFileW(wide.ptr, &find_data) orelse return false;
        if (handle == platform.INVALID_HANDLE_VALUE) return false;
        _ = platform.FindClose(handle);
        return true;
    }
    const root_z = alloc.dupeSentinel(u8, root, 0) catch return false;
    if (is_darwin) {
        const directory = std.c.opendir(root_z) orelse return false;
        _ = std.c.closedir(directory);
        return true;
    }
    const linux = main.platform.linux;
    const descriptor: i32 = @bitCast(@as(u32, @truncate(linux.openat(linux.AT.FDCWD, root_z, .{ .DIRECTORY = true }, 0))));
    if (descriptor < 0) return false;
    _ = linux.close(descriptor);
    return true;
}

/// True when any record of a Claude or Qwen transcript carries a top-level
/// `cwd` naming the filter's directory. Reads the whole file through the
/// archive-aware reader.
fn transcriptRecordsDirectory(gpa: Allocator, path: []const u8, filter: CwdFilter) bool {
    var arena = std.heap.ArenaAllocator.init(gpa);
    defer arena.deinit();
    const alloc = arena.allocator();
    const data = main.readEntireFile(alloc, path) catch return false;
    var lines = std.mem.splitScalar(u8, data, '\n');
    while (lines.next()) |raw| {
        if (std.mem.indexOf(u8, raw, "\"cwd\"") == null) continue;
        const line = std.mem.trim(u8, raw, " \t\r\n");
        const parsed = std.json.parseFromSliceLeaky(std.json.Value, alloc, line, .{}) catch continue;
        const object = switch (parsed) {
            .object => |value| value,
            else => continue,
        };
        const recorded = switch (object.get("cwd") orelse continue) {
            .string => |value| value,
            else => continue,
        };
        if (filter.matches(alloc, recorded)) return true;
    }
    return false;
}

/// Keeps Codex files (already matched on their session metadata) and the
/// Claude and Qwen files whose records name the filter's directory.
fn selectByRecordedDirectory(gpa: Allocator, alloc: Allocator, files: []DiscoveredFile, filter: CwdFilter) ![]DiscoveredFile {
    var kept: std.ArrayList(DiscoveredFile) = .empty;
    for (files) |file| {
        if (file.format == .codex or file.format == .kimi_code or transcriptRecordsDirectory(gpa, file.path, filter)) {
            try kept.append(alloc, file);
        }
    }
    return kept.toOwnedSlice(alloc);
}

// ─── Discovery ───────────────────────────────────────────────────────────────

const DiscoveredFile = struct {
    path: []const u8,
    slug: []const u8,
    session_id: []const u8,
    host_root: []const u8,
    format: walker_roots.TranscriptFormat = .claude_code,
    session_title: ?[]const u8 = null,
    session_created_at: ?[]const u8 = null,
    session_updated_at: ?[]const u8 = null,
};

fn discoverFiles(
    alloc: Allocator,
    roots: []const walker_roots.TranscriptRoot,
    since: ?f64,
    cwd_filter: ?CwdFilter,
) ![]DiscoveredFile {
    // alloc is arena-backed; an error path reclaims the list at arena
    // deinit, so no errdefer cleanup is needed.
    var out: std.ArrayList(DiscoveredFile) = .empty;
    var claimed = std.StringHashMap(void).init(alloc);
    defer claimed.deinit();

    for (roots) |root| {
        if (root.format == .kimi_code) {
            try discoverKimi(alloc, &out, root.path, since, cwd_filter, &claimed);
            continue;
        }
        if (root.format == .qwen_code) {
            try discoverQwen(alloc, &out, root.path, since);
            continue;
        }
        if (root.format == .codex) {
            try discoverCodex(alloc, &out, root.path, since, cwd_filter);
            continue;
        }
        var skipped_suffixes: u64 = 0;
        if (is_windows) {
            try discoverWindows(alloc, &out, root.path, since, &claimed, &skipped_suffixes);
        } else if (is_darwin) {
            try discoverDarwin(alloc, &out, root.path, since, &claimed, &skipped_suffixes);
        } else {
            try discoverLinux(alloc, &out, root.path, since, &claimed, &skipped_suffixes);
        }
        if (root.from_archive and skipped_suffixes > 0) {
            const message = try std.fmt.allocPrint(
                alloc,
                "walker: {s}: skipped {d} files with an unrecognized suffix\n",
                .{ root.path, skipped_suffixes },
            );
            main.writeStderr(message);
        }
    }
    return out.toOwnedSlice(alloc);
}

const DateDirectory = struct {
    name: []const u8,
    path: []const u8,
};

fn isNumericComponent(name: []const u8, expected_length: usize) bool {
    if (name.len != expected_length) return false;
    for (name) |character| {
        if (character < '0' or character > '9') return false;
    }
    return true;
}

fn discoverQwen(alloc: Allocator, out: *std.ArrayList(DiscoveredFile), root: []const u8, since: ?f64) !void {
    for (try listCodexDirectories(alloc, root)) |project| {
        const chats = try std.fmt.allocPrint(alloc, "{s}{c}chats", .{ project.path, main.PATH_SEP });
        for (try listCodexRollouts(alloc, chats, since, .qwen_code)) |path| {
            const name = std.fs.path.basename(path);
            try out.append(alloc, .{ .path = path, .slug = project.name, .session_id = name[0 .. name.len - 6], .host_root = root, .format = .qwen_code });
        }
    }
}

const KimiState = struct {
    id: ?[]const u8 = null,
    cwd: ?[]const u8 = null,
    title: ?[]const u8 = null,
    created_at: ?[]const u8 = null,
    updated_at: ?[]const u8 = null,
};

fn nonEmptyJsonStr(alloc: Allocator, obj: std.json.ObjectMap, key: []const u8) !?[]const u8 {
    const val = obj.get(key) orelse return null;
    const s = switch (val) {
        .string => |v| v,
        else => return null,
    };
    if (s.len == 0) return null;
    return try alloc.dupe(u8, s);
}

fn readKimiState(alloc: Allocator, session_dir: []const u8) !KimiState {
    const state_path = try std.fmt.allocPrint(alloc, "{s}{c}state.json", .{ session_dir, main.PATH_SEP });
    const body = main.readEntireFile(alloc, state_path) catch return .{};
    if (body.len == 0) return .{};
    var parsed = std.json.parseFromSlice(std.json.Value, alloc, body, .{}) catch return .{};
    defer parsed.deinit();
    const obj = switch (parsed.value) {
        .object => |v| v,
        else => return .{},
    };
    const cwd = (try nonEmptyJsonStr(alloc, obj, "cwd")) orelse (try nonEmptyJsonStr(alloc, obj, "workDir"));
    return .{
        .id = try nonEmptyJsonStr(alloc, obj, "id"),
        .cwd = cwd,
        .title = try nonEmptyJsonStr(alloc, obj, "title"),
        .created_at = if (obj.get("createdAt")) |v| try parseKimiStateTimestamp(alloc, v) else null,
        .updated_at = if (obj.get("updatedAt")) |v| try parseKimiStateTimestamp(alloc, v) else null,
    };
}

fn collectKimiSessionWires(
    alloc: Allocator,
    out: *std.ArrayList(DiscoveredFile),
    session_dir: []const u8,
    session_id: []const u8,
    cwd: []const u8,
    state: KimiState,
    root: []const u8,
    since: ?f64,
    cwd_filter: ?CwdFilter,
    claimed: *std.StringHashMap(void),
) !void {
    if (cwd_filter) |filter| {
        if (!filter.matches(alloc, cwd)) return;
    }
    const trimmed_dir = std.mem.trimEnd(u8, session_dir, "/\\");
    const agents_dir = try std.fmt.allocPrint(alloc, "{s}{c}agents", .{ trimmed_dir, main.PATH_SEP });
    for (try listCodexDirectories(alloc, agents_dir)) |agent| {
        for (try listCodexRollouts(alloc, agent.path, since, .kimi_code)) |wire_path| {
            const canonical = std.Io.Dir.cwd().realPathFileAlloc(std.Io.Threaded.global_single_threaded.io(), wire_path, alloc) catch wire_path;
            const claim_key = try std.fmt.allocPrint(alloc, "kimi:{s}", .{canonical});
            if (claimed.contains(claim_key)) continue;
            try claimed.put(claim_key, {});
            try out.append(alloc, .{
                .path = wire_path,
                .slug = cwd,
                .session_id = session_id,
                .host_root = root,
                .format = .kimi_code,
                .session_title = state.title,
                .session_created_at = state.created_at,
                .session_updated_at = state.updated_at,
            });
        }
    }
}

fn discoverKimi(
    alloc: Allocator,
    out: *std.ArrayList(DiscoveredFile),
    root: []const u8,
    since: ?f64,
    cwd_filter: ?CwdFilter,
    claimed: *std.StringHashMap(void),
) !void {
    // Trim at the join so the fallback does not introduce a different claim key.
    const walk_root = std.mem.trimEnd(u8, root, if (is_windows) "/\\" else "/");
    const index_path = try std.fmt.allocPrint(alloc, "{s}{c}session_index.jsonl", .{ walk_root, main.PATH_SEP });
    if (main.readEntireFile(alloc, index_path)) |index_body| {
        var lines = std.mem.splitScalar(u8, index_body, '\n');
        while (lines.next()) |raw_line| {
            const line = std.mem.trim(u8, raw_line, " \t\r");
            if (line.len == 0) continue;
            var parsed = std.json.parseFromSlice(std.json.Value, alloc, line, .{}) catch continue;
            defer parsed.deinit();
            const obj = switch (parsed.value) {
                .object => |v| v,
                else => continue,
            };
            const session_id = (try nonEmptyJsonStr(alloc, obj, "sessionId")) orelse continue;
            const session_dir = (try nonEmptyJsonStr(alloc, obj, "sessionDir")) orelse continue;
            if (!walker_roots.isExistingDir(alloc, session_dir)) continue;
            const state = try readKimiState(alloc, session_dir);
            const cwd = state.cwd orelse ((try nonEmptyJsonStr(alloc, obj, "workDir")) orelse "");
            try collectKimiSessionWires(alloc, out, session_dir, session_id, cwd, state, root, since, cwd_filter, claimed);
        }
    } else |_| {}

    const sessions_dir = try std.fmt.allocPrint(alloc, "{s}{c}sessions", .{ walk_root, main.PATH_SEP });
    for (try listCodexDirectories(alloc, sessions_dir)) |wd| {
        for (try listCodexDirectories(alloc, wd.path)) |entry| {
            if (!std.mem.startsWith(u8, entry.name, "session_") or entry.name.len <= 8) continue;
            const suffix = entry.name[8..];
            const state = try readKimiState(alloc, entry.path);
            const session_id = state.id orelse suffix;
            const cwd = state.cwd orelse "";
            try collectKimiSessionWires(alloc, out, entry.path, session_id, cwd, state, root, since, cwd_filter, claimed);
        }
    }
}

fn discoverCodex(
    alloc: Allocator,
    out: *std.ArrayList(DiscoveredFile),
    root: []const u8,
    since: ?f64,
    cwd_filter: ?CwdFilter,
) !void {
    const years = try listCodexDirectories(alloc, root);
    for (years) |year| {
        if (!isNumericComponent(year.name, 4)) continue;
        const months = try listCodexDirectories(alloc, year.path);
        for (months) |month| {
            if (!isNumericComponent(month.name, 2)) continue;
            const days = try listCodexDirectories(alloc, month.path);
            for (days) |day| {
                if (!isNumericComponent(day.name, 2)) continue;
                const rollouts = try listCodexRollouts(alloc, day.path, since, .codex);
                for (rollouts) |path| {
                    try appendCodexFile(alloc, out, root, path, cwd_filter);
                }
            }
        }
    }
}

fn appendCodexFile(
    alloc: Allocator,
    out: *std.ArrayList(DiscoveredFile),
    root: []const u8,
    path: []const u8,
    cwd_filter: ?CwdFilter,
) !void {
    const data = main.readFirstLine(alloc, path) catch return;
    const first_line = std.mem.trim(u8, data, " \t\r\n");
    if (first_line.len == 0) return;

    var parsed = std.json.parseFromSlice(std.json.Value, alloc, first_line, .{}) catch return;
    defer parsed.deinit();
    const object = switch (parsed.value) {
        .object => |value| value,
        else => return,
    };
    const entry_type = switch (object.get("type") orelse return) {
        .string => |value| value,
        else => return,
    };
    if (!std.mem.eql(u8, entry_type, "session_meta")) return;
    const payload = switch (object.get("payload") orelse return) {
        .object => |value| value,
        else => return,
    };
    const cwd = switch (payload.get("cwd") orelse return) {
        .string => |value| value,
        else => return,
    };
    if (cwd_filter) |filter| {
        if (!filter.matches(alloc, cwd)) return;
    }
    const session_value = payload.get("session_id") orelse payload.get("id") orelse return;
    const session_id = switch (session_value) {
        .string => |value| value,
        else => return,
    };
    try out.append(alloc, .{
        .path = path,
        .slug = try alloc.dupe(u8, cwd),
        .session_id = try alloc.dupe(u8, session_id),
        .host_root = root,
        .format = .codex,
    });
}

fn listCodexDirectories(alloc: Allocator, path: []const u8) ![]DateDirectory {
    if (is_windows) return listCodexDirectoriesWindows(alloc, path);
    if (is_darwin) return listCodexDirectoriesDarwin(alloc, path);
    return listCodexDirectoriesLinux(alloc, path);
}

fn listCodexRollouts(alloc: Allocator, path: []const u8, since: ?f64, format: walker_roots.TranscriptFormat) ![][]const u8 {
    if (is_windows) return listCodexRolloutsWindows(alloc, path, since, format);
    if (is_darwin) return listCodexRolloutsDarwin(alloc, path, since, format);
    return listCodexRolloutsLinux(alloc, path, since, format);
}

fn isRolloutName(name: []const u8, format: walker_roots.TranscriptFormat) bool {
    if (format == .kimi_code) return std.mem.eql(u8, name, "wire.jsonl");
    return (format == .qwen_code or std.mem.startsWith(u8, name, "rollout-")) and std.mem.endsWith(u8, name, ".jsonl");
}

fn listCodexDirectoriesWindows(alloc: Allocator, path: []const u8) ![]DateDirectory {
    const platform = main.platform;
    const pattern = try std.fmt.allocPrint(alloc, "{s}\\*", .{path});
    defer alloc.free(pattern);
    const wide_pattern = try main.widePath(alloc, pattern);
    defer alloc.free(wide_pattern);

    var result: std.ArrayList(DateDirectory) = .empty;
    var find_data: platform.WIN32_FIND_DATAW = undefined;
    const handle = platform.FindFirstFileW(wide_pattern.ptr, &find_data) orelse return &.{};
    if (handle == platform.INVALID_HANDLE_VALUE) return &.{};
    defer _ = platform.FindClose(handle);

    while (true) {
        if ((find_data.dwFileAttributes & platform.FILE_ATTRIBUTE_DIRECTORY) != 0) {
            const wide_name = std.mem.span(@as([*:0]const u16, @ptrCast(&find_data.cFileName)));
            const is_dot = wide_name.len == 1 and wide_name[0] == '.';
            const is_dot_dot = wide_name.len == 2 and wide_name[0] == '.' and wide_name[1] == '.';
            if (wide_name.len > 0 and !is_dot and !is_dot_dot) {
                const name = try std.unicode.utf16LeToUtf8Alloc(alloc, wide_name);
                try result.append(alloc, .{
                    .name = name,
                    .path = try std.fmt.allocPrint(alloc, "{s}\\{s}", .{ path, name }),
                });
            }
        }
        if (platform.FindNextFileW(handle, &find_data) == 0) break;
    }
    return result.toOwnedSlice(alloc);
}

fn listCodexRolloutsWindows(alloc: Allocator, path: []const u8, since: ?f64, format: walker_roots.TranscriptFormat) ![][]const u8 {
    const platform = main.platform;
    const pattern = try std.fmt.allocPrint(alloc, "{s}\\*", .{path});
    defer alloc.free(pattern);
    const wide_pattern = try main.widePath(alloc, pattern);
    defer alloc.free(wide_pattern);

    var result: std.ArrayList([]const u8) = .empty;
    var find_data: platform.WIN32_FIND_DATAW = undefined;
    const handle = platform.FindFirstFileW(wide_pattern.ptr, &find_data) orelse return &.{};
    if (handle == platform.INVALID_HANDLE_VALUE) return &.{};
    defer _ = platform.FindClose(handle);

    while (true) {
        if ((find_data.dwFileAttributes & platform.FILE_ATTRIBUTE_DIRECTORY) == 0) {
            const wide_name = std.mem.span(@as([*:0]const u16, @ptrCast(&find_data.cFileName)));
            const name = try std.unicode.utf16LeToUtf8Alloc(alloc, wide_name);
            defer alloc.free(name);
            const mtime_matches = if (since) |cutoff| find_data.ftLastWriteTime.toUnix() >= cutoff else true;
            if (isRolloutName(name, format) and mtime_matches) {
                try result.append(alloc, try std.fmt.allocPrint(alloc, "{s}\\{s}", .{ path, name }));
            }
        }
        if (platform.FindNextFileW(handle, &find_data) == 0) break;
    }
    return result.toOwnedSlice(alloc);
}

fn listCodexDirectoriesDarwin(alloc: Allocator, path: []const u8) ![]DateDirectory {
    const zero_path = try alloc.dupeSentinel(u8, path, 0);
    defer alloc.free(zero_path);
    const directory = std.c.opendir(zero_path) orelse return &.{};
    defer _ = std.c.closedir(directory);

    var result: std.ArrayList(DateDirectory) = .empty;
    while (std.c.readdir(directory)) |entry| {
        if (entry.type != std.c.DT.DIR) continue;
        const name_pointer: [*:0]const u8 = @ptrCast(&entry.name);
        const name = std.mem.span(name_pointer);
        if (name.len == 0) continue;
        if (name[0] == '.' and (name.len == 1 or (name.len == 2 and name[1] == '.'))) continue;
        const owned_name = try alloc.dupe(u8, name);
        try result.append(alloc, .{
            .name = owned_name,
            .path = try std.fmt.allocPrint(alloc, "{s}/{s}", .{ path, owned_name }),
        });
    }
    return result.toOwnedSlice(alloc);
}

fn listCodexRolloutsDarwin(alloc: Allocator, path: []const u8, since: ?f64, format: walker_roots.TranscriptFormat) ![][]const u8 {
    const zero_path = try alloc.dupeSentinel(u8, path, 0);
    defer alloc.free(zero_path);
    const directory = std.c.opendir(zero_path) orelse return &.{};
    defer _ = std.c.closedir(directory);

    var result: std.ArrayList([]const u8) = .empty;
    while (std.c.readdir(directory)) |entry| {
        if (entry.type != std.c.DT.REG and entry.type != std.c.DT.UNKNOWN) continue;
        const name_pointer: [*:0]const u8 = @ptrCast(&entry.name);
        const name = std.mem.span(name_pointer);
        if (!isRolloutName(name, format)) continue;
        const rollout_path = try std.fmt.allocPrint(alloc, "{s}/{s}", .{ path, name });
        if (since) |cutoff| {
            if (!mtimeOkDarwin(alloc, rollout_path, cutoff)) {
                alloc.free(rollout_path);
                continue;
            }
        }
        try result.append(alloc, rollout_path);
    }
    return result.toOwnedSlice(alloc);
}

fn listCodexDirectoriesLinux(alloc: Allocator, path: []const u8) ![]DateDirectory {
    const linux = main.platform.linux;
    const zero_path = try alloc.dupeSentinel(u8, path, 0);
    defer alloc.free(zero_path);
    const descriptor: i32 = @bitCast(@as(u32, @truncate(linux.openat(linux.AT.FDCWD, zero_path, .{ .DIRECTORY = true }, 0))));
    if (descriptor < 0) return &.{};
    defer _ = linux.close(descriptor);

    var result: std.ArrayList(DateDirectory) = .empty;
    var directory_buffer: [8192]u8 = undefined;
    while (true) {
        const count = linux.getdents64(descriptor, &directory_buffer, directory_buffer.len);
        const signed_count: isize = @bitCast(count);
        if (signed_count <= 0) break;
        var offset: usize = 0;
        while (offset < count) {
            const entry = @as(*align(1) const linux.dirent64, @ptrCast(&directory_buffer[offset]));
            offset += entry.reclen;
            if (entry.type != linux.DT.DIR) continue;
            const name_pointer: [*:0]const u8 = @ptrCast(&entry.name);
            const name = std.mem.span(name_pointer);
            if (name.len == 0) continue;
            if (name[0] == '.' and (name.len == 1 or (name.len == 2 and name[1] == '.'))) continue;
            const owned_name = try alloc.dupe(u8, name);
            try result.append(alloc, .{
                .name = owned_name,
                .path = try std.fmt.allocPrint(alloc, "{s}/{s}", .{ path, owned_name }),
            });
        }
    }
    return result.toOwnedSlice(alloc);
}

fn listCodexRolloutsLinux(alloc: Allocator, path: []const u8, since: ?f64, format: walker_roots.TranscriptFormat) ![][]const u8 {
    const linux = main.platform.linux;
    const zero_path = try alloc.dupeSentinel(u8, path, 0);
    defer alloc.free(zero_path);
    const descriptor: i32 = @bitCast(@as(u32, @truncate(linux.openat(linux.AT.FDCWD, zero_path, .{ .DIRECTORY = true }, 0))));
    if (descriptor < 0) return &.{};
    defer _ = linux.close(descriptor);

    var result: std.ArrayList([]const u8) = .empty;
    var directory_buffer: [8192]u8 = undefined;
    while (true) {
        const count = linux.getdents64(descriptor, &directory_buffer, directory_buffer.len);
        const signed_count: isize = @bitCast(count);
        if (signed_count <= 0) break;
        var offset: usize = 0;
        while (offset < count) {
            const entry = @as(*align(1) const linux.dirent64, @ptrCast(&directory_buffer[offset]));
            offset += entry.reclen;
            if (entry.type != linux.DT.REG and entry.type != linux.DT.UNKNOWN) continue;
            const name_pointer: [*:0]const u8 = @ptrCast(&entry.name);
            const name = std.mem.span(name_pointer);
            if (!isRolloutName(name, format)) continue;
            const rollout_path = try std.fmt.allocPrint(alloc, "{s}/{s}", .{ path, name });
            if (since) |cutoff| {
                if (!mtimeOkLinux(alloc, rollout_path, cutoff)) {
                    alloc.free(rollout_path);
                    continue;
                }
            }
            try result.append(alloc, rollout_path);
        }
    }
    return result.toOwnedSlice(alloc);
}

fn discoverWindows(alloc: Allocator, out: *std.ArrayList(DiscoveredFile), root: []const u8, since: ?f64, claimed: *std.StringHashMap(void), skipped_suffixes: *u64) !void {
    const platform = main.platform;
    const slug_pattern = try std.fmt.allocPrint(alloc, "{s}\\*", .{root});
    defer alloc.free(slug_pattern);
    const wpat = try main.widePath(alloc, slug_pattern);
    defer alloc.free(wpat);

    var fd: platform.WIN32_FIND_DATAW = undefined;
    const h = platform.FindFirstFileW(wpat.ptr, &fd) orelse return;
    if (h == platform.INVALID_HANDLE_VALUE) return;
    defer _ = platform.FindClose(h);

    while (true) {
        const is_dir = (fd.dwFileAttributes & platform.FILE_ATTRIBUTE_DIRECTORY) != 0;
        if (is_dir) {
            const name_w = std.mem.span(@as([*:0]const u16, @ptrCast(&fd.cFileName)));
            const skip = name_w.len == 0 or
                (name_w.len == 1 and name_w[0] == '.') or
                (name_w.len == 2 and name_w[0] == '.' and name_w[1] == '.');
            if (!skip) {
                const slug = try std.unicode.utf16LeToUtf8Alloc(alloc, name_w);
                try scanSlugJsonlWindows(alloc, out, root, slug, since, claimed, skipped_suffixes);
            }
        }
        if (platform.FindNextFileW(h, &fd) == 0) break;
    }
}

fn scanSlugJsonlWindows(alloc: Allocator, out: *std.ArrayList(DiscoveredFile), root: []const u8, slug: []const u8, since: ?f64, claimed: *std.StringHashMap(void), skipped_suffixes: *u64) !void {
    const platform = main.platform;
    const slug_dir = try std.fmt.allocPrint(alloc, "{s}\\{s}", .{ root, slug });
    // `*` (not `*.jsonl`): one pass classifies parent transcripts AND session
    // dirs, whose subagents/ are probed per SPEC "Discovery" under search.
    const pat = try std.fmt.allocPrint(alloc, "{s}\\*", .{slug_dir});
    defer alloc.free(pat);

    const wpat = try main.widePath(alloc, pat);
    defer alloc.free(wpat);

    var fd: platform.WIN32_FIND_DATAW = undefined;
    const h = platform.FindFirstFileW(wpat.ptr, &fd) orelse {
        alloc.free(slug_dir);
        return;
    };
    if (h == platform.INVALID_HANDLE_VALUE) {
        alloc.free(slug_dir);
        return;
    }
    defer _ = platform.FindClose(h);

    while (true) {
        const is_dir = (fd.dwFileAttributes & platform.FILE_ATTRIBUTE_DIRECTORY) != 0;
        const name_w = std.mem.span(@as([*:0]const u16, @ptrCast(&fd.cFileName)));
        if (is_dir) {
            const skip = name_w.len == 0 or
                (name_w.len == 1 and name_w[0] == '.') or
                (name_w.len == 2 and name_w[0] == '.' and name_w[1] == '.');
            if (!skip) {
                const sess = try std.unicode.utf16LeToUtf8Alloc(alloc, name_w);
                try scanSubagentsWindows(alloc, out, slug_dir, slug, sess, root, since, claimed, skipped_suffixes);
            }
        } else {
            const name = try std.unicode.utf16LeToUtf8Alloc(alloc, name_w);
            defer alloc.free(name);
            const sid = archive.parentSessionId(name) orelse {
                skipped_suffixes.* += 1;
                if (platform.FindNextFileW(h, &fd) == 0) break;
                continue;
            };
            if (since) |cutoff| {
                const mtime = fd.ftLastWriteTime.toUnix();
                if (mtime < cutoff) {
                    if (platform.FindNextFileW(h, &fd) == 0) break;
                    continue;
                }
            }
            const claim_key = try std.fmt.allocPrint(alloc, "{s}\x00{s}\x00", .{ slug, sid });
            if (claimed.contains(claim_key)) {
                alloc.free(claim_key);
                if (platform.FindNextFileW(h, &fd) == 0) break;
                continue;
            }
            try claimed.put(claim_key, {});
            const sid_owned = try alloc.dupe(u8, sid);
            const path = try std.fmt.allocPrint(alloc, "{s}\\{s}", .{ slug_dir, name });
            try out.append(alloc, .{
                .path = path,
                .slug = slug,
                .session_id = sid_owned,
                .host_root = root,
            });
        }
        if (platform.FindNextFileW(h, &fd) == 0) break;
    }
}

/// Subagents: <slug>/<session>/subagents/agent-*.jsonl. session_id is the
/// enclosing session dir name (the parent session), so subagent hits group
/// with the parent in sessions_matched.
fn scanSubagentsWindows(alloc: Allocator, out: *std.ArrayList(DiscoveredFile), slug_dir: []const u8, slug: []const u8, sess: []const u8, root: []const u8, since: ?f64, claimed: *std.StringHashMap(void), skipped_suffixes: *u64) !void {
    const platform = main.platform;
    const pat = try std.fmt.allocPrint(alloc, "{s}\\{s}\\subagents\\agent-*", .{ slug_dir, sess });
    defer alloc.free(pat);
    const wpat = try main.widePath(alloc, pat);
    defer alloc.free(wpat);

    var fd: platform.WIN32_FIND_DATAW = undefined;
    const h = platform.FindFirstFileW(wpat.ptr, &fd) orelse return;
    if (h == platform.INVALID_HANDLE_VALUE) return;
    defer _ = platform.FindClose(h);

    while (true) {
        const is_dir = (fd.dwFileAttributes & platform.FILE_ATTRIBUTE_DIRECTORY) != 0;
        if (!is_dir) {
            const name_w = std.mem.span(@as([*:0]const u16, @ptrCast(&fd.cFileName)));
            const name = try std.unicode.utf16LeToUtf8Alloc(alloc, name_w);
            defer alloc.free(name);
            const agent_id = archive.subagentAgentId(name) orelse {
                skipped_suffixes.* += 1;
                if (platform.FindNextFileW(h, &fd) == 0) break;
                continue;
            };
            if (since) |cutoff| {
                if (fd.ftLastWriteTime.toUnix() < cutoff) {
                    if (platform.FindNextFileW(h, &fd) == 0) break;
                    continue;
                }
            }
            const claim_key = try std.fmt.allocPrint(alloc, "{s}\x00{s}\x00{s}", .{ slug, sess, agent_id });
            if (claimed.contains(claim_key)) {
                alloc.free(claim_key);
                if (platform.FindNextFileW(h, &fd) == 0) break;
                continue;
            }
            try claimed.put(claim_key, {});
            const path = try std.fmt.allocPrint(alloc, "{s}\\{s}\\subagents\\{s}", .{ slug_dir, sess, name });
            try out.append(alloc, .{
                .path = path,
                .slug = slug,
                .session_id = try alloc.dupe(u8, sess),
                .host_root = root,
            });
        }
        if (platform.FindNextFileW(h, &fd) == 0) break;
    }
}

fn discoverDarwin(alloc: Allocator, out: *std.ArrayList(DiscoveredFile), root: []const u8, since: ?f64, claimed: *std.StringHashMap(void), skipped_suffixes: *u64) !void {
    const root_z = try alloc.dupeSentinel(u8, root, 0);
    defer alloc.free(root_z);
    const root_dir = std.c.opendir(root_z) orelse return;
    defer _ = std.c.closedir(root_dir);

    while (std.c.readdir(root_dir)) |ent| {
        if (ent.type != std.c.DT.DIR) continue;
        const name_ptr: [*:0]const u8 = @ptrCast(&ent.name);
        const slug = std.mem.span(name_ptr);
        if (slug.len == 0) continue;
        if (slug[0] == '.' and (slug.len == 1 or (slug.len == 2 and slug[1] == '.'))) continue;

        const slug_owned = try alloc.dupe(u8, slug);
        try scanSlugJsonlDarwin(alloc, out, root, slug_owned, since, claimed, skipped_suffixes);
    }
}

fn scanSlugJsonlDarwin(alloc: Allocator, out: *std.ArrayList(DiscoveredFile), root: []const u8, slug: []const u8, since: ?f64, claimed: *std.StringHashMap(void), skipped_suffixes: *u64) !void {
    const slug_dir = try std.fmt.allocPrint(alloc, "{s}/{s}", .{ root, slug });
    const slug_z = try alloc.dupeSentinel(u8, slug_dir, 0);
    defer alloc.free(slug_z);
    const dir = std.c.opendir(slug_z) orelse {
        alloc.free(slug_dir);
        return;
    };
    defer _ = std.c.closedir(dir);

    while (std.c.readdir(dir)) |ent| {
        const name_ptr: [*:0]const u8 = @ptrCast(&ent.name);
        const name = std.mem.span(name_ptr);
        if (ent.type == std.c.DT.DIR) {
            if (name.len == 0) continue;
            if (name[0] == '.' and (name.len == 1 or (name.len == 2 and name[1] == '.'))) continue;
            try scanSubagentsDarwin(alloc, out, slug_dir, slug, name, root, since, claimed, skipped_suffixes);
            continue;
        }
        if (ent.type != std.c.DT.REG and ent.type != std.c.DT.UNKNOWN) continue;
        const sid = archive.parentSessionId(name) orelse {
            skipped_suffixes.* += 1;
            continue;
        };

        const path = try std.fmt.allocPrint(alloc, "{s}/{s}", .{ slug_dir, name });
        if (since) |cutoff| {
            if (!mtimeOkDarwin(alloc, path, cutoff)) {
                alloc.free(path);
                continue;
            }
        }
        const claim_key = try std.fmt.allocPrint(alloc, "{s}\x00{s}\x00", .{ slug, sid });
        if (claimed.contains(claim_key)) {
            alloc.free(claim_key);
            alloc.free(path);
            continue;
        }
        try claimed.put(claim_key, {});
        const sid_owned = try alloc.dupe(u8, sid);
        try out.append(alloc, .{
            .path = path,
            .slug = slug,
            .session_id = sid_owned,
            .host_root = root,
        });
    }
}

/// Subagents: <slug>/<session>/subagents/agent-*.jsonl. session_id is the
/// enclosing session dir name (the parent session), so subagent hits group
/// with the parent in sessions_matched.
fn scanSubagentsDarwin(alloc: Allocator, out: *std.ArrayList(DiscoveredFile), slug_dir: []const u8, slug: []const u8, sess: []const u8, root: []const u8, since: ?f64, claimed: *std.StringHashMap(void), skipped_suffixes: *u64) !void {
    const sub_dir = try std.fmt.allocPrint(alloc, "{s}/{s}/subagents", .{ slug_dir, sess });
    const sub_z = try alloc.dupeSentinel(u8, sub_dir, 0);
    defer alloc.free(sub_z);
    const dir = std.c.opendir(sub_z) orelse {
        alloc.free(sub_dir);
        return;
    };
    defer _ = std.c.closedir(dir);

    while (std.c.readdir(dir)) |ent| {
        if (ent.type != std.c.DT.REG and ent.type != std.c.DT.UNKNOWN) continue;
        const name_ptr: [*:0]const u8 = @ptrCast(&ent.name);
        const name = std.mem.span(name_ptr);
        const agent_id = archive.subagentAgentId(name) orelse {
            skipped_suffixes.* += 1;
            continue;
        };

        const path = try std.fmt.allocPrint(alloc, "{s}/{s}", .{ sub_dir, name });
        if (since) |cutoff| {
            if (!mtimeOkDarwin(alloc, path, cutoff)) {
                alloc.free(path);
                continue;
            }
        }
        const claim_key = try std.fmt.allocPrint(alloc, "{s}\x00{s}\x00{s}", .{ slug, sess, agent_id });
        if (claimed.contains(claim_key)) {
            alloc.free(claim_key);
            alloc.free(path);
            continue;
        }
        try claimed.put(claim_key, {});
        try out.append(alloc, .{
            .path = path,
            .slug = slug,
            .session_id = try alloc.dupe(u8, sess),
            .host_root = root,
        });
    }
}

fn mtimeOkDarwin(alloc: Allocator, path: []const u8, earliest: f64) bool {
    const zpath = alloc.dupeSentinel(u8, path, 0) catch return true;
    defer alloc.free(zpath);
    var st: std.c.Stat = undefined;
    if (std.c.fstatat(std.c.AT.FDCWD, zpath, &st, 0) != 0) return true;
    const mt = st.mtime();
    const mtime = @as(f64, @floatFromInt(mt.sec)) +
        @as(f64, @floatFromInt(mt.nsec)) / 1_000_000_000.0;
    return mtime >= earliest;
}

fn discoverLinux(alloc: Allocator, out: *std.ArrayList(DiscoveredFile), root: []const u8, since: ?f64, claimed: *std.StringHashMap(void), skipped_suffixes: *u64) !void {
    const linux = main.platform.linux;
    const root_z = try alloc.dupeSentinel(u8, root, 0);
    defer alloc.free(root_z);
    const root_fd_ret = linux.openat(linux.AT.FDCWD, root_z, .{ .DIRECTORY = true }, 0);
    const root_fd: i32 = @bitCast(@as(u32, @truncate(root_fd_ret)));
    if (root_fd < 0) return;
    defer _ = linux.close(root_fd);

    var dent_buf: [8192]u8 = undefined;
    while (true) {
        const n = linux.getdents64(root_fd, &dent_buf, dent_buf.len);
        const signed: isize = @bitCast(n);
        if (signed <= 0) break;

        var offset: usize = 0;
        while (offset < n) {
            const entry = @as(*align(1) const linux.dirent64, @ptrCast(&dent_buf[offset]));
            offset += entry.reclen;

            if (entry.type != linux.DT.DIR) continue;
            const name_ptr: [*:0]const u8 = @ptrCast(&entry.name);
            const slug = std.mem.span(name_ptr);
            if (slug.len == 0) continue;
            if (slug[0] == '.' and (slug.len == 1 or (slug.len == 2 and slug[1] == '.'))) continue;

            const slug_owned = try alloc.dupe(u8, slug);
            try scanSlugJsonlLinux(alloc, out, root, slug_owned, since, claimed, skipped_suffixes);
        }
    }
}

fn scanSlugJsonlLinux(alloc: Allocator, out: *std.ArrayList(DiscoveredFile), root: []const u8, slug: []const u8, since: ?f64, claimed: *std.StringHashMap(void), skipped_suffixes: *u64) !void {
    const linux = main.platform.linux;
    const slug_dir = try std.fmt.allocPrint(alloc, "{s}/{s}", .{ root, slug });
    const slug_z = try alloc.dupeSentinel(u8, slug_dir, 0);
    defer alloc.free(slug_z);
    const slug_fd: i32 = @bitCast(@as(u32, @truncate(linux.openat(linux.AT.FDCWD, slug_z, .{ .DIRECTORY = true }, 0))));
    // Non-directory root entries (e.g. a stray file in the slug position)
    // fail the openat; slug_dir is arena-backed, so just return.
    if (slug_fd < 0) return;
    defer _ = linux.close(slug_fd);

    var dent_buf: [8192]u8 = undefined;
    while (true) {
        const n = linux.getdents64(slug_fd, &dent_buf, dent_buf.len);
        const signed: isize = @bitCast(n);
        if (signed <= 0) break;

        var offset: usize = 0;
        while (offset < n) {
            const entry = @as(*align(1) const linux.dirent64, @ptrCast(&dent_buf[offset]));
            offset += entry.reclen;

            const name_ptr: [*:0]const u8 = @ptrCast(&entry.name);
            const name = std.mem.span(name_ptr);
            if (entry.type == linux.DT.DIR) {
                if (name.len == 0) continue;
                if (name[0] == '.' and (name.len == 1 or (name.len == 2 and name[1] == '.'))) continue;
                try scanSubagentsLinux(alloc, out, slug_dir, slug, name, root, since, claimed, skipped_suffixes);
                continue;
            }
            if (entry.type != linux.DT.REG and entry.type != linux.DT.UNKNOWN) continue;
            const sid = archive.parentSessionId(name) orelse {
                skipped_suffixes.* += 1;
                continue;
            };

            const path = try std.fmt.allocPrint(alloc, "{s}/{s}", .{ slug_dir, name });
            if (since) |cutoff| {
                if (!mtimeOkLinux(alloc, path, cutoff)) {
                    alloc.free(path);
                    continue;
                }
            }
            const claim_key = try std.fmt.allocPrint(alloc, "{s}\x00{s}\x00", .{ slug, sid });
            if (claimed.contains(claim_key)) {
                alloc.free(claim_key);
                alloc.free(path);
                continue;
            }
            try claimed.put(claim_key, {});
            const sid_owned = try alloc.dupe(u8, sid);
            try out.append(alloc, .{
                .path = path,
                .slug = slug,
                .session_id = sid_owned,
                .host_root = root,
            });
        }
    }
}

/// Subagents: <slug>/<session>/subagents/agent-*.jsonl. session_id is the
/// enclosing session dir name (the parent session), so subagent hits group
/// with the parent in sessions_matched.
fn scanSubagentsLinux(alloc: Allocator, out: *std.ArrayList(DiscoveredFile), slug_dir: []const u8, slug: []const u8, sess: []const u8, root: []const u8, since: ?f64, claimed: *std.StringHashMap(void), skipped_suffixes: *u64) !void {
    const linux = main.platform.linux;
    const sub_dir = try std.fmt.allocPrint(alloc, "{s}/{s}/subagents", .{ slug_dir, sess });
    const sub_z = try alloc.dupeSentinel(u8, sub_dir, 0);
    defer alloc.free(sub_z);
    const sub_fd: i32 = @bitCast(@as(u32, @truncate(linux.openat(linux.AT.FDCWD, sub_z, .{ .DIRECTORY = true }, 0))));
    if (sub_fd < 0) {
        alloc.free(sub_dir);
        return;
    }
    defer _ = linux.close(sub_fd);

    var dent_buf: [8192]u8 = undefined;
    while (true) {
        const n = linux.getdents64(sub_fd, &dent_buf, dent_buf.len);
        const signed: isize = @bitCast(n);
        if (signed <= 0) break;

        var offset: usize = 0;
        while (offset < n) {
            const entry = @as(*align(1) const linux.dirent64, @ptrCast(&dent_buf[offset]));
            offset += entry.reclen;

            if (entry.type != linux.DT.REG and entry.type != linux.DT.UNKNOWN) continue;
            const name_ptr: [*:0]const u8 = @ptrCast(&entry.name);
            const name = std.mem.span(name_ptr);
            const agent_id = archive.subagentAgentId(name) orelse {
                skipped_suffixes.* += 1;
                continue;
            };

            const path = try std.fmt.allocPrint(alloc, "{s}/{s}", .{ sub_dir, name });
            if (since) |cutoff| {
                if (!mtimeOkLinux(alloc, path, cutoff)) {
                    alloc.free(path);
                    continue;
                }
            }
            const claim_key = try std.fmt.allocPrint(alloc, "{s}\x00{s}\x00{s}", .{ slug, sess, agent_id });
            if (claimed.contains(claim_key)) {
                alloc.free(claim_key);
                alloc.free(path);
                continue;
            }
            try claimed.put(claim_key, {});
            try out.append(alloc, .{
                .path = path,
                .slug = slug,
                .session_id = try alloc.dupe(u8, sess),
                .host_root = root,
            });
        }
    }
}

fn mtimeOkLinux(alloc: Allocator, path: []const u8, earliest: f64) bool {
    const linux = main.platform.linux;
    const zpath = alloc.dupeSentinel(u8, path, 0) catch return true;
    defer alloc.free(zpath);
    var statx_buf: linux.Statx = std.mem.zeroes(linux.Statx);
    const ret = linux.statx(linux.AT.FDCWD, zpath, 0, .{ .MTIME = true }, &statx_buf);
    const signed: isize = @bitCast(ret);
    if (signed < 0) return true;
    const mtime = @as(f64, @floatFromInt(statx_buf.mtime.sec)) +
        @as(f64, @floatFromInt(statx_buf.mtime.nsec)) / 1_000_000_000.0;
    return mtime >= earliest;
}

// ─── Snippet ─────────────────────────────────────────────────────────────────

fn nudgeWhitespace(text: []const u8, cut: usize, direction: i32, max_nudge: usize) usize {
    if (cut == 0 or cut == text.len) return cut;
    if (direction < 0) {
        const lo = if (cut > max_nudge) cut - max_nudge else 0;
        var i = cut;
        while (i > lo) : (i -= 1) {
            const b = text[i - 1];
            if (b == ' ' or b == '\t' or b == '\n' or b == '\r') return i;
        }
    } else {
        const hi = @min(cut + max_nudge, text.len);
        var i = cut;
        while (i < hi) : (i += 1) {
            const b = text[i];
            if (b == ' ' or b == '\t' or b == '\n' or b == '\r') return i;
        }
    }
    return cut;
}

// Nudge idx forward to the next UTF-8 character boundary (mirrors Rust's
// str::is_char_boundary walk). A continuation byte has top bits 10
// (0x80..0xBF); text.len is always a boundary. Prevents a snippet cut from
// splitting a multibyte codepoint. See SPEC.md "Snippet boundaries".
fn nudgeCharBoundary(text: []const u8, idx_in: usize) usize {
    var idx = idx_in;
    while (idx < text.len and (text[idx] & 0xC0) == 0x80) : (idx += 1) {}
    return idx;
}

fn makeSnippet(text: []const u8, first_match: [2]usize, snippet_chars: u32) []const u8 {
    const half: usize = @intCast(snippet_chars / 2);
    const mstart = first_match[0];
    const mend = first_match[1];
    var lo: usize = if (mstart > half) mstart - half else 0;
    var hi: usize = @min(mend + half, text.len);
    lo = nudgeCharBoundary(text, lo);
    hi = nudgeCharBoundary(text, hi);
    if (lo > 0) lo = nudgeWhitespace(text, lo, -1, 20);
    if (hi < text.len) hi = nudgeWhitespace(text, hi, 1, 20);
    lo = nudgeCharBoundary(text, lo);
    hi = nudgeCharBoundary(text, hi);
    return text[lo..hi];
}

// ─── Hit + context ───────────────────────────────────────────────────────────

const ContextTurn = struct {
    role: []const u8,
    text: []const u8,
    timestamp: []const u8,
};

const Hit = struct {
    timestamp: f64,
    timestamp_str: []const u8,
    session_id: []const u8,
    cwd_slug: []const u8,
    host_root: []const u8,
    file_path: []const u8,
    line_number: u32,
    role: []const u8,
    snippet: []const u8,
    match_offsets: [][2]usize,
    context_before: []ContextTurn,
    context_after: []ContextTurn,
    session_title: ?[]const u8 = null,
    session_created_at: ?[]const u8 = null,
    session_updated_at: ?[]const u8 = null,
};

fn roleMatches(filter: Role, role: []const u8) bool {
    return switch (filter) {
        .both => true,
        .user => std.mem.eql(u8, role, "user"),
        .assistant => std.mem.eql(u8, role, "assistant"),
    };
}

fn buildContext(alloc: Allocator, msgs: []const ScanMessage, hit_idx: usize, n: u32) !struct { before: []ContextTurn, after: []ContextTurn } {
    if (n == 0) return .{ .before = &.{}, .after = &.{} };
    const nn: usize = n;
    const start: usize = if (hit_idx > nn) hit_idx - nn else 0;
    var before: std.ArrayList(ContextTurn) = .empty;
    var i: usize = start;
    while (i < hit_idx) : (i += 1) {
        try before.append(alloc, .{
            .role = msgs[i].role,
            .text = msgs[i].text_default,
            .timestamp = msgs[i].timestamp_str,
        });
    }
    var after: std.ArrayList(ContextTurn) = .empty;
    const end: usize = @min(hit_idx + 1 + nn, msgs.len);
    i = hit_idx + 1;
    while (i < end) : (i += 1) {
        try after.append(alloc, .{
            .role = msgs[i].role,
            .text = msgs[i].text_default,
            .timestamp = msgs[i].timestamp_str,
        });
    }
    return .{
        .before = try before.toOwnedSlice(alloc),
        .after = try after.toOwnedSlice(alloc),
    };
}

/// The emitted `file_path`: `path` cleaned lexically (SPEC "`file_path`
/// spelling"), as Go's `filepath.Clean` does, without touching the filesystem.
fn cleanFilePath(alloc: Allocator, path: []const u8) ![]const u8 {
    const cleaned = try std.fs.path.resolve(alloc, &.{path});
    // Zig upper-cases a Windows drive letter; the other walkers keep it.
    if (builtin.os.tag == .windows and path.len > 1 and path[1] == ':') cleaned[0] = path[0];
    return cleaned;
}

test "core: file paths are cleaned lexically" {
    const cases = [_][2][]const u8{
        .{ "./root/proj/s.jsonl", "root/proj/s.jsonl" },
        .{ "root//proj/./s.jsonl", "root/proj/s.jsonl" },
        .{ "root/proj/../proj/s.jsonl", "root/proj/s.jsonl" },
        .{ "../../root/s.jsonl", "../../root/s.jsonl" },
        .{ "/../root/s.jsonl", "/root/s.jsonl" },
    };
    for (cases) |case| {
        const cleaned = try cleanFilePath(std.testing.allocator, case[0]);
        defer std.testing.allocator.free(cleaned);
        const expected = try std.testing.allocator.dupe(u8, case[1]);
        defer std.testing.allocator.free(expected);
        std.mem.replaceScalar(u8, expected, '/', std.fs.path.sep);
        try std.testing.expectEqualStrings(expected, cleaned);
    }
}

fn processFile(
    alloc: Allocator,
    file: DiscoveredFile,
    args: SearchArgs,
    pattern: *const Pattern,
    out: *std.ArrayList(Hit),
) !void {
    const msgs = try scanFile(alloc, file.path, file.format, args.include_queue_ops);
    const file_path = try cleanFilePath(alloc, file.path);
    for (msgs, 0..) |m, idx| {
        if (!roleMatches(args.role, m.role)) continue;
        if (!args.include_tool_blocks and m.is_only_tool_blocks) continue;
        if (m.timestamp) |ts| {
            if (args.since) |s| if (ts < s) continue;
            if (args.until) |u| if (ts > u) continue;
        } else if (args.since != null or args.until != null) {
            continue;
        }
        const searchable = if (args.include_tool_blocks) m.text_with_tools else m.text_default;
        if (searchable.len == 0) continue;

        const matches = try findAllMatches(alloc, pattern, searchable);
        defer alloc.free(matches);
        if (matches.len == 0) continue;

        const snippet_slice = makeSnippet(searchable, matches[0], args.snippet_chars);
        const snippet_owned = try alloc.dupe(u8, snippet_slice);
        const snippet_matches = try findAllMatches(alloc, pattern, snippet_owned);
        const ctx = try buildContext(alloc, msgs, idx, args.context);

        try out.append(alloc, .{
            .timestamp = m.timestamp orelse 0.0,
            .timestamp_str = m.timestamp_str,
            .session_id = file.session_id,
            .cwd_slug = file.slug,
            .host_root = file.host_root,
            .file_path = file_path,
            .line_number = m.line_number,
            .role = m.role,
            .snippet = snippet_owned,
            .match_offsets = snippet_matches,
            .context_before = ctx.before,
            .context_after = ctx.after,
            .session_title = file.session_title,
            .session_created_at = file.session_created_at,
            .session_updated_at = file.session_updated_at,
        });
    }
}

// ─── Worker pool ─────────────────────────────────────────────────────────────

const SearchWorker = struct {
    arena: std.heap.ArenaAllocator,
    hits: std.ArrayList(Hit),
};

fn searchDoWork(
    worker: *SearchWorker,
    queue_cur: *std.atomic.Value(usize),
    files: []const DiscoveredFile,
    args: SearchArgs,
    pattern: *const Pattern,
) void {
    const wa = worker.arena.allocator();
    while (true) {
        const i = queue_cur.fetchAdd(1, .seq_cst);
        if (i >= files.len) break;
        const f = files[i];
        processFile(wa, f, args, pattern, &worker.hits) catch {};
    }
}

// ─── Sort + dedup ────────────────────────────────────────────────────────────

/// Newest first, then session id, line number and file path (SPEC "Ordering").
/// The path is compared bytewise and makes the order total: one session can sit
/// under several project folders, and workers finish in any order.
fn hitLessThan(_: void, a: Hit, b: Hit) bool {
    if (a.timestamp != b.timestamp) return a.timestamp > b.timestamp;
    const ord = std.mem.order(u8, a.session_id, b.session_id);
    if (ord != .eq) return ord == .lt;
    if (a.line_number != b.line_number) return a.line_number < b.line_number;
    return std.mem.order(u8, a.file_path, b.file_path) == .lt;
}

test "core: hits order by time, session, line then bytewise path" {
    const make = struct {
        fn hit(timestamp: f64, session: []const u8, line: u32, path: []const u8) Hit {
            return .{
                .timestamp = timestamp,
                .timestamp_str = "",
                .session_id = session,
                .cwd_slug = "",
                .host_root = "",
                .file_path = path,
                .line_number = line,
                .role = "",
                .snippet = "",
                .match_offsets = &.{},
                .context_before = &.{},
                .context_after = &.{},
            };
        }
    };
    const ordered = [_]Hit{
        make.hit(2.0, "b", 2, "root/proj-old/s.jsonl"),
        make.hit(2.0, "b", 2, "root/proj/s.jsonl"),
        make.hit(2.0, "b", 3, "root/a/s.jsonl"),
        make.hit(2.0, "c", 1, "root/a/s.jsonl"),
        make.hit(1.0, "a", 1, "root/a/s.jsonl"),
    };
    for (ordered[0 .. ordered.len - 1], ordered[1..]) |first, second| {
        try std.testing.expect(hitLessThan({}, first, second));
        try std.testing.expect(!hitLessThan({}, second, first));
    }
}

// ─── Output ──────────────────────────────────────────────────────────────────

fn writeHitJson(w: *Buf, h: Hit) !void {
    try w.appendStr("{\"type\":\"hit\",\"session_id\":");
    try writeJsonString(w, h.session_id);
    try w.appendStr(",\"cwd_slug\":");
    try writeJsonString(w, h.cwd_slug);
    try w.appendStr(",\"host_root\":");
    try writeJsonString(w, h.host_root);
    try w.appendStr(",\"file_path\":");
    try writeJsonString(w, h.file_path);
    try w.appendFmt(",\"line_number\":{d}", .{h.line_number});
    try w.appendStr(",\"timestamp\":");
    try writeJsonString(w, h.timestamp_str);
    try w.appendStr(",\"role\":");
    try writeJsonString(w, h.role);
    try w.appendStr(",\"snippet\":");
    try writeJsonString(w, h.snippet);
    try w.appendStr(",\"match_offsets\":[");
    for (h.match_offsets, 0..) |m, k| {
        if (k > 0) try w.appendStr(",");
        try w.appendFmt("[{d},{d}]", .{ m[0], m[1] });
    }
    try w.appendStr("],\"context_before\":[");
    for (h.context_before, 0..) |t, k| {
        if (k > 0) try w.appendStr(",");
        try writeCtxTurn(w, t);
    }
    try w.appendStr("],\"context_after\":[");
    for (h.context_after, 0..) |t, k| {
        if (k > 0) try w.appendStr(",");
        try writeCtxTurn(w, t);
    }
    try w.appendStr("]");
    if (h.session_title) |title| {
        try w.appendStr(",\"session_title\":");
        try writeJsonString(w, title);
    }
    if (h.session_created_at) |created| {
        try w.appendStr(",\"session_created_at\":");
        try writeJsonString(w, created);
    }
    if (h.session_updated_at) |updated| {
        try w.appendStr(",\"session_updated_at\":");
        try writeJsonString(w, updated);
    }
    try w.appendStr("}");
}

fn writeCtxTurn(w: *Buf, t: ContextTurn) !void {
    try w.appendStr("{\"role\":");
    try writeJsonString(w, t.role);
    try w.appendStr(",\"text\":");
    try writeJsonString(w, t.text);
    try w.appendStr(",\"timestamp\":");
    try writeJsonString(w, t.timestamp);
    try w.appendStr("}");
}

fn writeSummaryJson(w: *Buf, hits: u64, sessions: u64, roots: u64, files: u64, truncated: bool, elapsed_ms: u64) !void {
    try w.appendFmt(
        "{{\"type\":\"summary\",\"hits\":{d},\"sessions_matched\":{d},\"roots_walked\":{d},\"files_walked\":{d},\"truncated\":{s},\"elapsed_ms\":{d}}}",
        .{ hits, sessions, roots, files, if (truncated) "true" else "false", elapsed_ms },
    );
}

// ─── Top-level run ───────────────────────────────────────────────────────────

pub fn run(gpa: Allocator, argv: [][]const u8) !void {
    const t0 = main.perfNow();
    const frq = main.perfFreq();

    var arena = std.heap.ArenaAllocator.init(gpa);
    defer arena.deinit();
    const alloc = arena.allocator();

    const args = try parseArgs(alloc, argv);

    var pattern = compilePattern(alloc, args.pattern, args.regex, args.case_sensitive) catch {
        writeStderrFmt(alloc, "walker: search: bad pattern\n", .{});
        std.process.exit(2);
    };
    defer pattern.deinit();

    const resolved_roots = try walker_roots.resolveSearchRoots(alloc, args.projects_root, args.extra_roots, args.archive_roots, args.read_config);
    var selected_roots: std.ArrayList(walker_roots.TranscriptRoot) = .empty;
    for (resolved_roots) |root| {
        if (args.transcript_format) |format| {
            if (root.format != format) continue;
        }
        try selected_roots.append(alloc, root);
    }
    const roots = try selected_roots.toOwnedSlice(alloc);
    var files = try discoverFiles(alloc, roots, args.since, args.cwd);
    if (args.cwd) |filter| {
        files = try selectByRecordedDirectory(gpa, alloc, files, filter);
        if (files.len == 0) {
            for (roots) |root| {
                if (rootReadable(alloc, root.path)) {
                    writeStderrFmt(alloc, "walker: search: no transcript under the reachable roots records a working directory matching --cwd {s}\n", .{filter.spelling});
                    break;
                }
            }
        }
    }
    const files_walked: u64 = files.len;
    const roots_walked: u64 = roots.len;

    // Worker pool: each worker scans a subset of files using its own arena
    // (arena allocators are not thread-safe). Worker arenas hold the Hit
    // string slices (snippets, context turns, etc.) and stay alive via the
    // bottom defer until after the output buffer is written to stdout.
    const ncpu = std.Thread.getCpuCount() catch 4;
    const nw = @min(8, ncpu);
    const workers = try alloc.alloc(SearchWorker, nw);
    for (workers) |*w| w.* = .{
        .arena = std.heap.ArenaAllocator.init(gpa),
        .hits = .empty,
    };
    defer for (workers) |*w| w.arena.deinit();

    var queue_cur = std.atomic.Value(usize).init(0);
    const threads = try alloc.alloc(std.Thread, nw);
    for (workers, 0..) |_, i| {
        threads[i] = try std.Thread.spawn(
            .{},
            searchDoWork,
            .{ &workers[i], &queue_cur, files, args, &pattern },
        );
    }
    for (threads) |th| th.join();

    var hits: std.ArrayList(Hit) = .empty;
    for (workers) |*w| try hits.appendSlice(alloc, w.hits.items);

    std.mem.sort(Hit, hits.items, {}, hitLessThan);

    // sessions_matched counted BEFORE truncation
    var session_set = std.StringHashMap(void).init(alloc);
    defer session_set.deinit();
    for (hits.items) |h| {
        const key = try std.fmt.allocPrint(alloc, "{s}/{s}", .{ h.cwd_slug, h.session_id });
        try session_set.put(key, {});
    }
    const sessions_matched: u64 = session_set.count();

    const total_unfiltered: u64 = hits.items.len;
    const truncated = total_unfiltered > args.limit;
    const limit_us: usize = args.limit;
    if (truncated) {
        hits.shrinkRetainingCapacity(limit_us);
    }

    const elapsed_ms: u64 = @intCast(@divTrunc((main.perfNow() - t0) * 1000, frq));
    const hits_output: u64 = if (args.count_only) total_unfiltered else hits.items.len;

    var w = Buf{ .alloc = alloc };
    switch (args.format) {
        .jsonl => {
            if (!args.count_only) {
                for (hits.items) |h| {
                    try writeHitJson(&w, h);
                    try w.appendStr("\n");
                }
            }
            try writeSummaryJson(&w, hits_output, sessions_matched, roots_walked, files_walked, truncated, elapsed_ms);
            try w.appendStr("\n");
            main.writeStdout(w.items());
        },
        .pretty => {
            if (!args.count_only) {
                for (hits.items) |h| {
                    w.appendFmt("[{s}] cwd={s} role={s} session={s}\n", .{ h.timestamp_str, h.cwd_slug, h.role, h.session_id }) catch {};
                    w.appendFmt("  {s}:{d}\n", .{ h.file_path, h.line_number }) catch {};
                    for (h.context_before) |t| {
                        w.appendFmt("  before: {s}\n", .{truncateForDisplay(t.text)}) catch {};
                    }
                    if (h.match_offsets.len > 0) {
                        const mo = h.match_offsets[0];
                        const ms = @min(mo[0], h.snippet.len);
                        const me = @min(mo[1], h.snippet.len);
                        w.appendFmt("  >>> {s}[{s}]{s} <<<\n", .{ h.snippet[0..ms], h.snippet[ms..me], h.snippet[me..] }) catch {};
                    } else {
                        w.appendFmt("  {s}\n", .{h.snippet}) catch {};
                    }
                    for (h.context_after) |t| {
                        w.appendFmt("  after:  {s}\n", .{truncateForDisplay(t.text)}) catch {};
                    }
                    w.appendStr("\n") catch {};
                }
            }
            w.appendFmt("{d} hits in {d} sessions across {d} roots ({d} files). truncated={s} elapsed {d}ms.\n", .{
                hits_output,                        sessions_matched, roots_walked, files_walked,
                if (truncated) "true" else "false", elapsed_ms,
            }) catch {};
            main.writeStdout(w.items());
        },
    }

    if (truncated) {
        writeStderrFmt(alloc, "walker: search: truncated to --limit={d} (had {d} total); narrow with --since\n", .{ args.limit, total_unfiltered });
    }
}

fn truncateForDisplay(s: []const u8) []const u8 {
    return if (s.len <= 120) s else s[0..120];
}

// ─── --cwd path tests ────────────────────────────────────────────────────────

fn testFilter(alloc: Allocator, value: []const u8) !CwdFilter {
    var diagnostic: []const u8 = "";
    return CwdFilter.parse(alloc, value, "/work/base", &diagnostic);
}

fn testKey(alloc: Allocator, value: []const u8) ![]const u8 {
    const filter = try testFilter(alloc, value);
    try std.testing.expectEqual(@as(usize, 1), filter.keys.len);
    return filter.keys[0];
}

test "core: windows paths ignore separator style, case and trailing separators" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    const recorded = "C:\\Dev\\Example\\Project";
    const spellings = [_][]const u8{
        "C:\\Dev\\Example\\Project",
        "C:/Dev/Example/Project",
        "c:\\dev\\example\\project",
        "C:\\Dev\\Example\\Project\\",
        "C:/Dev/Example/Project//",
        "C:\\Dev\\Example\\other\\..\\.\\Project",
    };
    for (spellings) |spelling| {
        try std.testing.expect((try testFilter(alloc, spelling)).matches(alloc, recorded));
    }
    try std.testing.expect(!(try testFilter(alloc, "C:\\Dev\\Example")).matches(alloc, recorded));
    try std.testing.expect(!(try testFilter(alloc, "D:\\Dev\\Example\\Project")).matches(alloc, recorded));
}

test "core: posix paths stay case-sensitive and exact" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    const recorded = "/work/Project";
    for ([_][]const u8{ "/work/Project", "/work/Project/", "/work/./Project", "/work/x/../Project", "//work/Project" }) |spelling| {
        try std.testing.expect((try testFilter(alloc, spelling)).matches(alloc, recorded));
    }
    for ([_][]const u8{ "/work/project", "/work", "/work/Project-extra", "/" }) |spelling| {
        try std.testing.expect(!(try testFilter(alloc, spelling)).matches(alloc, recorded));
    }
    try std.testing.expectEqualStrings("p|/", try testKey(alloc, "/.."));
}

test "core: git bash spelling reads both ways and only on the query side" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    const both = try testFilter(alloc, "/c/Dev/Example/Project");
    try std.testing.expect(both.matches(alloc, "C:\\Dev\\Example\\Project"));
    try std.testing.expect(both.matches(alloc, "/c/Dev/Example/Project"));
    try std.testing.expect(!both.matches(alloc, "/c/dev/example/project"));
    try std.testing.expect((try testFilter(alloc, "/c")).matches(alloc, "C:\\"));
    try std.testing.expectEqual(@as(usize, 1), (try testFilter(alloc, "/cc/x")).keys.len);
    try std.testing.expect(!(try testFilter(alloc, "C:\\Dev\\Example\\Project")).matches(alloc, "/c/Dev/Example/Project"));
}

test "core: unc paths match with either separator and any case" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    const recorded = "\\\\server\\share\\Project";
    for ([_][]const u8{ "\\\\server\\share\\Project", "//SERVER/share/project/", "\\\\SERVER\\\\SHARE\\Project\\" }) |spelling| {
        try std.testing.expect((try testFilter(alloc, spelling)).matches(alloc, recorded));
    }
    try std.testing.expect(!(try testFilter(alloc, "\\\\server\\share\\Other")).matches(alloc, recorded));
    try std.testing.expectEqualStrings("p|/server", try testKey(alloc, "//server"));
    try std.testing.expectEqualStrings("p|/xy/z", try testKey(alloc, "///xy/z"));
    try std.testing.expectEqual(@as(usize, 2), (try testFilter(alloc, "//ab/cd")).keys.len);
    try std.testing.expectEqual(@as(usize, 3), (try testFilter(alloc, "//a/b")).keys.len);
}

test "core: windows case folding covers the documented alphabets" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    const pairs = [_][2][]const u8{
        .{ "\u{c9}t\u{e9}", "\u{e9}t\u{e9}" },
        .{ "\u{141}\u{f3}d\u{17a}", "\u{142}\u{f3}d\u{17a}" },
        .{ "\u{178}", "\u{ff}" },
        .{ "\u{139}\u{179}", "\u{13a}\u{17a}" },
        .{ "\u{391}\u{392}", "\u{3b1}\u{3b2}" },
        .{ "\u{416}\u{401}", "\u{436}\u{451}" },
        .{ "\u{130}", "\u{130}" },
    };
    for (pairs) |pair| {
        const upper = try std.fmt.allocPrint(alloc, "C:\\{s}", .{pair[0]});
        const lower = try std.fmt.allocPrint(alloc, "c:\\{s}", .{pair[1]});
        try std.testing.expectEqualStrings(try testKey(alloc, upper), try testKey(alloc, lower));
    }
    try std.testing.expect(!std.mem.eql(u8, try testKey(alloc, "/work/\u{c9}"), try testKey(alloc, "/work/\u{e9}")));
    try std.testing.expect(!std.mem.eql(u8, try testKey(alloc, "C:\\\u{d7}"), try testKey(alloc, "C:\\\u{f7}")));
    try std.testing.expectEqual(@as(u21, 0x3A2), foldCodePoint(0x3A2));
    try std.testing.expectEqual(@as(u21, 0x138), foldCodePoint(0x138));
    try std.testing.expectEqual(@as(u21, 0xD7), foldCodePoint(0xD7));
    const invalid = try foldWindows(alloc, "A\xff\xc3");
    try std.testing.expectEqualStrings("a\xff\xc3", invalid);
}

test "core: relative values resolve in the invoking directory's syntax" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    const Case = struct { value: []const u8, base: []const u8, expected: []const u8 };
    const cases = [_]Case{
        .{ .value = ".", .base = "/work/base", .expected = "p|/work/base" },
        .{ .value = "a/../b/./c", .base = "/work/base", .expected = "p|/work/base/b/c" },
        .{ .value = "../../../..", .base = "/work/base", .expected = "p|/" },
        .{ .value = "a\\b", .base = "/work/base", .expected = "p|/work/base/a\\b" },
        .{ .value = "child", .base = "C:\\Users\\Me", .expected = "w|c:\\users\\me\\child" },
        .{ .value = "a\\b/c", .base = "C:\\Users\\Me", .expected = "w|c:\\users\\me\\a\\b\\c" },
        .{ .value = "..", .base = "D:\\", .expected = "w|d:\\" },
        .{ .value = "child", .base = "\\\\Server\\Share\\Dir", .expected = "w|\\\\server\\share\\dir\\child" },
    };
    for (cases) |case| {
        var diagnostic: []const u8 = "";
        const filter = try CwdFilter.parse(alloc, case.value, case.base, &diagnostic);
        try std.testing.expectEqualStrings(case.expected, filter.keys[0]);
    }
}

test "core: unreadable values are loud errors" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    const values = [_][]const u8{ "", "   ", "C:", "C:project", "\\rooted", "\\\\server", "/x\x00y" };
    for (values) |value| {
        var diagnostic: []const u8 = "";
        try std.testing.expectError(error.Unreadable, CwdFilter.parse(alloc, value, "/work/base", &diagnostic));
        try std.testing.expect(diagnostic.len > 0);
    }
    const invokings = [_]?[]const u8{ null, "", "relative", "C:" };
    for (invokings) |invoking| {
        var diagnostic: []const u8 = "";
        try std.testing.expectError(error.Unreadable, CwdFilter.parse(alloc, "child", invoking, &diagnostic));
    }
    var args = [_][]const u8{ "needle", "--cwd", "C:\\Dev" };
    try std.testing.expectError(error.OutOfMemory, parseArgs(std.testing.failing_allocator, &args));
}

test "core: recorded directories that are not absolute never match" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    const any = try testFilter(alloc, "/work/base");
    for ([_][]const u8{ "", "   ", "relative/dir", "C:", "\\rooted" }) |recorded| {
        try std.testing.expect(!any.matches(alloc, recorded));
    }
}

test "core: the process working directory is an absolute path" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    const directory = currentDirectory(alloc) orelse return error.SkipZigTest;
    var diagnostic: []const u8 = "";
    const filter = try CwdFilter.parse(alloc, ".", directory, &diagnostic);
    try std.testing.expect(filter.matches(alloc, directory));
    try std.testing.expect(rootReadable(alloc, directory));
    try std.testing.expect(!rootReadable(alloc, "/no/such/walker/root"));
}

test "core: directory selection keeps codex files and checks the rest" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    var directory = std.testing.tmpDir(.{});
    defer directory.cleanup();
    const lines = [_][]const u8{
        "not json \"cwd\"",
        "{\"type\":\"summary\"}",
        "{\"cwd\":7}",
        "{\"cwd\":\"/work/alpha\"}",
        "{\"message\":{\"cwd\":\"/work/nested\"}}",
        "{\"cwd\":\"/work/beta\"}",
    };
    try directory.dir.writeFile(std.testing.io, .{ .sub_path = "session.jsonl", .data = try std.mem.join(alloc, "\n", &lines) });
    const folder = try directory.dir.realPathFileAlloc(std.testing.io, ".", alloc);
    const transcript = try std.fmt.allocPrint(alloc, "{s}{c}session.jsonl", .{ folder, PATH_SEP });
    const never_read = try std.fmt.allocPrint(alloc, "{s}{c}never-read.jsonl", .{ folder, PATH_SEP });
    var candidates = [_]DiscoveredFile{
        .{ .path = transcript, .slug = "s", .session_id = "claude", .host_root = "", .format = .claude_code },
        .{ .path = transcript, .slug = "s", .session_id = "qwen", .host_root = "", .format = .qwen_code },
        .{ .path = never_read, .slug = "s", .session_id = "codex", .host_root = "", .format = .codex },
    };
    const beta = try selectByRecordedDirectory(std.testing.allocator, alloc, &candidates, try testFilter(alloc, "/work/beta"));
    try std.testing.expectEqual(@as(usize, 3), beta.len);
    const nested = try selectByRecordedDirectory(std.testing.allocator, alloc, &candidates, try testFilter(alloc, "/work/nested"));
    try std.testing.expectEqual(@as(usize, 1), nested.len);
    try std.testing.expectEqualStrings("codex", nested[0].session_id);
    const alpha = try testFilter(alloc, "/work/alpha");
    try std.testing.expect(transcriptRecordsDirectory(std.testing.allocator, transcript, alpha));
    try std.testing.expect(!transcriptRecordsDirectory(std.testing.allocator, never_read, alpha));
}

test "core: discoverKimi preserves trailing separator host_root and deduplicates wires" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    const io = std.testing.io;
    var directory = std.testing.tmpDir(.{});
    defer directory.cleanup();

    const session_subpath = "sessions/project/session_test";
    try directory.dir.createDirPath(io, session_subpath ++ "/agents/agent");
    try directory.dir.writeFile(io, .{ .sub_path = session_subpath ++ "/agents/agent/wire.jsonl", .data = "" });
    const session_dir = try directory.dir.realPathFileAlloc(io, session_subpath, alloc);
    const index_row = try std.json.Stringify.valueAlloc(alloc, .{
        .sessionId = "indexed-session",
        .sessionDir = session_dir,
    }, .{});
    try directory.dir.writeFile(io, .{ .sub_path = "session_index.jsonl", .data = index_row });
    const root = try directory.dir.realPathFileAlloc(io, ".", alloc);
    const spelled_root = try std.fmt.allocPrint(alloc, "{s}{c}", .{ root, PATH_SEP });

    var files: std.ArrayList(DiscoveredFile) = .empty;
    var claimed = std.StringHashMap(void).init(alloc);
    try discoverKimi(alloc, &files, spelled_root, null, null, &claimed);

    try std.testing.expectEqual(@as(usize, 1), files.items.len);
    try std.testing.expectEqualStrings("indexed-session", files.items[0].session_id);
    try std.testing.expectEqualStrings(spelled_root, files.items[0].host_root);
}

test "os_specific: Kimi index keeps distinct wires reached through symlink parents" {
    if (is_windows) return error.SkipZigTest;
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    const io = std.testing.io;
    var directory = std.testing.tmpDir(.{});
    defer directory.cleanup();

    for ([_][]const u8{ "session", "other/session" }) |session| {
        const agent = try std.fs.path.join(alloc, &.{ session, "agents", "agent" });
        try directory.dir.createDirPath(io, agent);
        const wire = try std.fs.path.join(alloc, &.{ agent, "wire.jsonl" });
        try directory.dir.writeFile(io, .{ .sub_path = wire, .data = "" });
    }
    try directory.dir.createDirPath(io, "other/child");
    try directory.dir.symLink(io, "other/child", "link", .{ .is_directory = true });
    const root = try directory.dir.realPathFileAlloc(io, ".", alloc);
    const linked = try std.json.Stringify.valueAlloc(alloc, .{ .sessionId = "linked", .sessionDir = try std.fmt.allocPrint(alloc, "{s}/link/../session", .{root}) }, .{});
    const direct = try std.json.Stringify.valueAlloc(alloc, .{ .sessionId = "direct", .sessionDir = try std.fmt.allocPrint(alloc, "{s}/session", .{root}) }, .{});
    const index = try std.mem.join(alloc, "\n", &.{ linked, direct });
    try directory.dir.writeFile(io, .{ .sub_path = "session_index.jsonl", .data = index });

    var files: std.ArrayList(DiscoveredFile) = .empty;
    var claimed = std.StringHashMap(void).init(alloc);
    try discoverKimi(alloc, &files, root, null, null, &claimed);

    try std.testing.expectEqual(@as(usize, 2), files.items.len);
}

test "core: discoverKimi deduplicates relative root against absolute index sessionDir" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    const io = std.testing.io;
    var directory = std.testing.tmpDir(.{});
    defer directory.cleanup();

    const indexed_subpath = "sessions/wd/session_k";
    const fallback_subpath = "sessions/wd/session_fb";
    for ([_][]const u8{ indexed_subpath, fallback_subpath }) |subpath| {
        const agent = try std.fs.path.join(alloc, &.{ subpath, "agents", "main" });
        try directory.dir.createDirPath(io, agent);
        const wire = try std.fs.path.join(alloc, &.{ agent, "wire.jsonl" });
        try directory.dir.writeFile(io, .{ .sub_path = wire, .data = "" });
    }
    const session_dir = try directory.dir.realPathFileAlloc(io, indexed_subpath, alloc);
    const index_row = try std.json.Stringify.valueAlloc(alloc, .{
        .sessionId = "indexed-k",
        .sessionDir = session_dir,
    }, .{});
    try directory.dir.writeFile(io, .{ .sub_path = "session_index.jsonl", .data = index_row });
    const cwd = try std.Io.Dir.cwd().realPathFileAlloc(io, ".", alloc);
    const root = try directory.dir.realPathFileAlloc(io, ".", alloc);
    const rel_root = try std.fs.path.relativeAlloc(alloc, cwd, null, cwd, root);

    var files: std.ArrayList(DiscoveredFile) = .empty;
    var claimed = std.StringHashMap(void).init(alloc);
    try discoverKimi(alloc, &files, rel_root, null, null, &claimed);

    try std.testing.expectEqual(@as(usize, 2), files.items.len);
    try std.testing.expectEqualStrings("indexed-k", files.items[0].session_id);
    try std.testing.expectEqualStrings(rel_root, files.items[0].host_root);
    try std.testing.expectEqualStrings("fb", files.items[1].session_id);
    try std.testing.expectEqualStrings(rel_root, files.items[1].host_root);
    try std.testing.expect(!std.fs.path.isAbsolute(files.items[1].path));
}

test "os_specific: Kimi index deduplicates symlink-parent alias to same wire" {
    if (is_windows) return error.SkipZigTest;
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    const io = std.testing.io;
    var directory = std.testing.tmpDir(.{});
    defer directory.cleanup();

    try directory.dir.createDirPath(io, "other/session/agents/agent");
    try directory.dir.writeFile(io, .{ .sub_path = "other/session/agents/agent/wire.jsonl", .data = "" });
    try directory.dir.createDirPath(io, "other/child");
    try directory.dir.symLink(io, "other/child", "link", .{ .is_directory = true });
    const root = try directory.dir.realPathFileAlloc(io, ".", alloc);
    const linked = try std.json.Stringify.valueAlloc(alloc, .{ .sessionId = "linked", .sessionDir = try std.fmt.allocPrint(alloc, "{s}/link/../session", .{root}) }, .{});
    const other = try std.json.Stringify.valueAlloc(alloc, .{ .sessionId = "other", .sessionDir = try std.fmt.allocPrint(alloc, "{s}/other/session", .{root}) }, .{});
    const index = try std.mem.join(alloc, "\n", &.{ linked, other });
    try directory.dir.writeFile(io, .{ .sub_path = "session_index.jsonl", .data = index });

    var files: std.ArrayList(DiscoveredFile) = .empty;
    var claimed = std.StringHashMap(void).init(alloc);
    try discoverKimi(alloc, &files, root, null, null, &claimed);

    try std.testing.expectEqual(@as(usize, 1), files.items.len);
    try std.testing.expectEqualStrings("linked", files.items[0].session_id);
}

test "core: regex anchors, alternation, and leading (?m) match RE2 semantics" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();

    // Subject-only ^ and $ ignore interior newlines.
    var p_start = try compilePattern(std.testing.allocator, "^answer", true, false);
    defer p_start.deinit();
    try std.testing.expectEqualSlices([2]usize, &.{.{ 0, 6 }}, try findAllMatches(alloc, &p_start, "answer\nsecond"));
    try std.testing.expectEqual(@as(usize, 0), (try findAllMatches(alloc, &p_start, "\nanswer")).len);

    var p_end = try compilePattern(std.testing.allocator, "answer$", true, false);
    defer p_end.deinit();
    try std.testing.expectEqualSlices([2]usize, &.{.{ 6, 12 }}, try findAllMatches(alloc, &p_end, "first\nanswer"));
    try std.testing.expectEqual(@as(usize, 0), (try findAllMatches(alloc, &p_end, "answer\n")).len);

    // Leading (?m) enables line-boundary anchors and honors case sensitivity.
    var p_ml_start = try compilePattern(std.testing.allocator, "(?m)^answer", true, false);
    defer p_ml_start.deinit();
    try std.testing.expectEqualSlices(
        [2]usize,
        &.{ .{ 0, 6 }, .{ 7, 13 } },
        try findAllMatches(alloc, &p_ml_start, "Answer\nanswer"),
    );
    var p_ml_start_cs = try compilePattern(std.testing.allocator, "(?m)^answer", true, true);
    defer p_ml_start_cs.deinit();
    try std.testing.expectEqualSlices(
        [2]usize,
        &.{.{ 7, 13 }},
        try findAllMatches(alloc, &p_ml_start_cs, "Answer\nanswer"),
    );

    var p_ml_end = try compilePattern(std.testing.allocator, "(?m)answer$", true, false);
    defer p_ml_end.deinit();
    try std.testing.expectEqualSlices(
        [2]usize,
        &.{ .{ 0, 6 }, .{ 7, 13 } },
        try findAllMatches(alloc, &p_ml_end, "answer\nAnswer"),
    );

    // Top-level alternation keeps anchors branch-local and chooses leftmost-first.
    var p_alt_start = try compilePattern(std.testing.allocator, "^answer|needle", true, false);
    defer p_alt_start.deinit();
    try std.testing.expectEqualSlices(
        [2]usize,
        &.{ .{ 0, 6 }, .{ 14, 20 }, .{ 21, 27 } },
        try findAllMatches(alloc, &p_alt_start, "answer\nanswer needle\nneedle"),
    );

    var p_alt_end = try compilePattern(std.testing.allocator, "answer|needle$", true, false);
    defer p_alt_end.deinit();
    try std.testing.expectEqualSlices(
        [2]usize,
        &.{ .{ 7, 13 }, .{ 14, 20 }, .{ 21, 27 } },
        try findAllMatches(alloc, &p_alt_end, "needle\nanswer answer\nneedle"),
    );

    var p_leftmost = try compilePattern(std.testing.allocator, "a|ab", true, true);
    defer p_leftmost.deinit();
    try std.testing.expectEqualSlices([2]usize, &.{.{ 0, 1 }}, try findAllMatches(alloc, &p_leftmost, "ab"));

    // Escaped metachars and alternation inside character classes stay literal.
    var p_esc = try compilePattern(std.testing.allocator, "\\^answer|answer\\$|\\|", true, false);
    defer p_esc.deinit();
    try std.testing.expectEqualSlices(
        [2]usize,
        &.{ .{ 0, 7 }, .{ 8, 9 }, .{ 10, 17 } },
        try findAllMatches(alloc, &p_esc, "^answer | answer$"),
    );

    // Unsupported forms reject with UnsupportedMetachar and free prior branches.
    try std.testing.expectError(error.UnsupportedMetachar, compileRegex(std.testing.allocator, "^*", false));
    try std.testing.expectError(error.UnsupportedMetachar, compileRegex(std.testing.allocator, "$+", false));
    try std.testing.expectError(error.UnsupportedMetachar, compileRegex(std.testing.allocator, "^?", false));
    try std.testing.expectError(error.UnsupportedMetachar, compileRegex(std.testing.allocator, "foo(?m)bar", false));
    try std.testing.expectError(error.UnsupportedMetachar, compileRegex(std.testing.allocator, "a|(", false));
}

test "core: kimi float timestamps and non-text content shapes" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();

    const msg = (try parseKimiScanMessage(alloc, "{\"type\":\"context.append_message\",\"message\":{\"role\":\"user\",\"content\":\"hi\"},\"time\":1736899200000.0}", 1)).?;
    try std.testing.expectEqualStrings("2025-01-15T00:00:00.000Z", msg.timestamp_str);
    try std.testing.expect((try parseKimiScanMessage(alloc, "{\"type\":\"context.append_message\",\"message\":{\"role\":\"user\",\"content\":42}}", 2)) == null);
    try std.testing.expect((try parseKimiStateTimestamp(alloc, .{ .string = "1969-12-31T23:59:59Z" })) == null);
}
