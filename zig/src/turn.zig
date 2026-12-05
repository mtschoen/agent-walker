// One transcript line read into a turn. Shared by cost (main.zig), events
// (events.zig) and pace-hourly (pace_hourly.zig) so every mode accepts the
// same lines. Handles both the Claude assistant shape and the Antigravity
// PLANNER_RESPONSE shape. Mirrors cpp/turn.hpp.

const std = @import("std");
const Allocator = std.mem.Allocator;
const main = @import("main.zig");
const pricing = @import("pricing.zig");

/// String members point into the line buffer, or into `alloc` when the JSON
/// string carried escapes or the id was synthesized ("agy-step:<step_index>");
/// both outlive the call. Empty message_id /
/// timestamp / model mean absent.
pub const Turn = struct {
    message_id: []const u8 = "",
    timestamp: []const u8 = "",
    model: []const u8 = "",
    usage: pricing.Usage = .{},
    is_assistant: bool = false,
    is_antigravity: bool = false,
};

/// One line's scanner, plus the offsets of lone-surrogate escapes that
/// readTurn rewrote to � before scanning (empty for nearly every line).
/// std.json.Scanner validates every escape, even in a value it skips, so the
/// rewrite lets an ignored value (content, tool input) carry one; a string
/// this reader decodes (a walked key or a read field) that held one fails the
/// line instead, as serde_json does in the Rust walker.
const Reader = struct {
    scanner: std.json.Scanner,
    alloc: Allocator,
    rewritten: []const usize,

    /// Fails when the token read since `start` covered a rewritten escape.
    fn checkSpan(self: *Reader, start: usize) !void {
        for (self.rewritten) |offset| {
            if (offset >= start and offset < self.scanner.cursor) return error.LoneSurrogate;
        }
    }

    fn key(self: *Reader) !?[]const u8 {
        const start = self.scanner.cursor;
        const name = try main.parseObjectKey(&self.scanner, self.alloc);
        try self.checkSpan(start);
        return name;
    }

    /// A string value, or null after skipping any other value as a leaf.
    fn string(self: *Reader) !?[]const u8 {
        if ((try self.scanner.peekNextTokenType()) != .string) {
            try self.skipLeaf();
            return null;
        }
        const start = self.scanner.cursor;
        const text = try main.parseStringValue(&self.scanner, self.alloc);
        try self.checkSpan(start);
        return text;
    }

    /// Skips a field value of the wrong type the way the Rust walker's leaf
    /// reader does: an object's own keys are decoded (so checked), and
    /// everything below them is skipped unchecked.
    fn skipLeaf(self: *Reader) !void {
        if ((try self.scanner.peekNextTokenType()) != .object_begin) return self.skip();
        _ = try self.scanner.next();
        while (try self.key()) |_| try self.skip();
    }

    fn count(self: *Reader) !u64 {
        return main.parseU64Value(&self.scanner, self.alloc);
    }

    /// main.enterObject, except that a string in place of the object is
    /// decoded (so checked), the way the Rust visitors decode it.
    fn enterObject(self: *Reader) !bool {
        if ((try self.scanner.peekNextTokenType()) == .string) {
            _ = try self.string();
            return false;
        }
        return main.enterObject(&self.scanner);
    }

    fn skip(self: *Reader) !void {
        try self.scanner.skipValue();
    }
};

/// Reads a message.usage object leniently per field (SPEC "Lenient per-field
/// parsing"), including the nested cache_creation and server_tool_use objects.
/// A nested key that is not an object prices as zero, as in the Python model.
fn readUsage(reader: *Reader) !pricing.Usage {
    var usage: pricing.Usage = .{};
    while (try reader.key()) |key| {
        if (std.mem.eql(u8, key, "cache_creation")) {
            usage.cache_write_5m_tokens = 0;
            usage.cache_write_1h_tokens = 0;
            if (!try reader.enterObject()) continue;
            while (try reader.key()) |nested| {
                if (std.mem.eql(u8, nested, "ephemeral_5m_input_tokens")) {
                    usage.cache_write_5m_tokens = try reader.count();
                } else if (std.mem.eql(u8, nested, "ephemeral_1h_input_tokens")) {
                    usage.cache_write_1h_tokens = try reader.count();
                } else {
                    try reader.skip();
                }
            }
        } else if (std.mem.eql(u8, key, "server_tool_use")) {
            usage.web_search_requests = 0;
            if (!try reader.enterObject()) continue;
            while (try reader.key()) |nested| {
                if (std.mem.eql(u8, nested, "web_search_requests")) {
                    usage.web_search_requests = try reader.count();
                } else {
                    try reader.skip();
                }
            }
        } else if (std.mem.eql(u8, key, "input_tokens")) {
            usage.input_tokens = try reader.count();
        } else if (std.mem.eql(u8, key, "output_tokens")) {
            usage.output_tokens = try reader.count();
        } else if (std.mem.eql(u8, key, "cache_read_input_tokens")) {
            usage.cache_read_tokens = try reader.count();
        } else if (std.mem.eql(u8, key, "cache_creation_input_tokens")) {
            usage.cache_write_tokens = try reader.count();
        } else {
            try reader.skip();
        }
    }
    return usage;
}

/// Claude shape: the `message` object (role, id, model, usage).
const ClaudeMessage = struct {
    message_id: []const u8 = "",
    model: []const u8 = "",
    usage: pricing.Usage = .{},
    role_assistant: bool = false,
};

fn readMessage(reader: *Reader, out: *ClaudeMessage) !void {
    while (try reader.key()) |key| {
        if (std.mem.eql(u8, key, "role")) {
            if (try reader.string()) |role| out.role_assistant = std.mem.eql(u8, role, "assistant");
        } else if (std.mem.eql(u8, key, "id")) {
            if (try reader.string()) |id| {
                if (id.len > 0) out.message_id = id;
            }
        } else if (std.mem.eql(u8, key, "model")) {
            if (try reader.string()) |model| out.model = model;
        } else if (std.mem.eql(u8, key, "usage")) {
            if (!try reader.enterObject()) continue;
            out.usage = try readUsage(reader);
        } else {
            try reader.skip();
        }
    }
}

/// Renders a JSON integer or string step_index as its text, like Python's
/// f"{value}" for those two types. Floats, booleans, nulls, objects and arrays
/// render nothing (the SPEC is silent on them, so they count as no id).
fn readStepIndex(reader: *Reader) !?[]const u8 {
    switch (try reader.scanner.peekNextTokenType()) {
        .number => {
            const token = try reader.scanner.nextAlloc(reader.alloc, .alloc_if_needed);
            const slice: []const u8 = switch (token) {
                .number, .allocated_number => |text| text,
                else => return null,
            };
            if (std.fmt.parseInt(i64, slice, 10)) |signed| {
                return try std.fmt.allocPrint(reader.alloc, "{d}", .{signed});
            } else |_| {}
            if (std.fmt.parseInt(u64, slice, 10)) |unsigned| {
                return try std.fmt.allocPrint(reader.alloc, "{d}", .{unsigned});
            } else |_| {}
            return null;
        },
        .string => return try reader.string(),
        else => {
            try reader.skipLeaf();
            return null;
        },
    }
}

/// Reads one line as a single JSON object followed only by whitespace
/// (SPEC "Line-level"); any other document fails with an error.
fn readLine(alloc: Allocator, line: []const u8, rewritten: []const usize) !?Turn {
    var reader: Reader = .{
        .scanner = std.json.Scanner.initCompleteInput(alloc, line),
        .alloc = alloc,
        .rewritten = rewritten,
    };
    defer reader.scanner.deinit();
    if (!try main.enterObject(&reader.scanner)) return null;

    var claude_timestamp: []const u8 = "";
    var claude: ClaudeMessage = .{};
    var message_seen = false;

    var planner = false;
    var planner_timestamp: []const u8 = "";
    var planner_model: []const u8 = "";
    var planner_usage: pricing.Usage = .{};
    var step_index_text: ?[]const u8 = null;

    while (try reader.key()) |key| {
        if (std.mem.eql(u8, key, "timestamp")) {
            if (try reader.string()) |timestamp| claude_timestamp = timestamp;
        } else if (std.mem.eql(u8, key, "message")) {
            if (!try reader.enterObject()) continue;
            message_seen = true;
            try readMessage(&reader, &claude);
        } else if (std.mem.eql(u8, key, "type")) {
            if (try reader.string()) |kind| planner = std.mem.eql(u8, kind, "PLANNER_RESPONSE");
        } else if (std.mem.eql(u8, key, "created_at")) {
            if (try reader.string()) |created_at| planner_timestamp = created_at;
        } else if (std.mem.eql(u8, key, "step_index")) {
            step_index_text = try readStepIndex(&reader);
        } else if (std.mem.eql(u8, key, "model")) {
            if (try reader.string()) |model| planner_model = model;
        } else if (std.mem.eql(u8, key, "input_tokens")) {
            planner_usage.input_tokens = try reader.count();
        } else if (std.mem.eql(u8, key, "cache_read_tokens")) {
            planner_usage.cache_read_tokens = try reader.count();
        } else if (std.mem.eql(u8, key, "cache_creation_tokens")) {
            planner_usage.cache_write_tokens = try reader.count();
        } else if (std.mem.eql(u8, key, "output_tokens")) {
            planner_usage.output_tokens = try reader.count();
        } else {
            try reader.skip();
        }
    }
    // After the top-level object only whitespace may follow: the scanner
    // returns end_of_document then, and a SyntaxError for anything else.
    if ((try reader.scanner.next()) != .end_of_document) return error.SyntaxError;

    if (planner) {
        return .{
            .is_assistant = true,
            .is_antigravity = true,
            .timestamp = planner_timestamp,
            .model = planner_model,
            .usage = planner_usage,
            .message_id = if (step_index_text) |text| try std.fmt.allocPrint(alloc, "agy-step:{s}", .{text}) else "",
        };
    }

    return .{
        .is_assistant = message_seen and claude.role_assistant,
        .timestamp = claude_timestamp,
        .message_id = claude.message_id,
        .model = claude.model,
        .usage = claude.usage,
    };
}

/// The four hex digits at `text[0..4]` as one UTF-16 code unit, or null.
fn hexCodeUnit(text: []const u8) ?u16 {
    if (text.len < 4) return null;
    var unit: u16 = 0;
    for (text[0..4]) |character| unit = unit * 16 + (std.fmt.charToDigit(character, 16) catch return null);
    return unit;
}

/// A copy of `line` with every lone-surrogate \u escape (a high half not
/// followed by a low-half escape, or a low half on its own) rewritten to
/// �, which keeps every offset; null when the line has none. Node's
/// JSON.stringify writes such escapes for strings cut mid-character.
const Repaired = struct { text: []const u8, offsets: []const usize };

fn rewriteLoneSurrogates(alloc: Allocator, line: []const u8) !?Repaired {
    var offsets: std.ArrayList(usize) = .empty;
    var index: usize = 0;
    while (std.mem.indexOfScalarPos(u8, line, index, '\\')) |slash| {
        // Every escape is at least two bytes; skipping both keeps an escaped
        // backslash from starting a \u escape.
        index = slash + 2;
        if (index > line.len or line[slash + 1] != 'u') continue;
        const unit = hexCodeUnit(line[index..]) orelse continue;
        index += 4;
        if (!std.unicode.utf16IsHighSurrogate(unit) and !std.unicode.utf16IsLowSurrogate(unit)) continue;
        const low_follows = index + 2 <= line.len and std.mem.startsWith(u8, line[index..], "\\u") and
            std.unicode.utf16IsLowSurrogate(hexCodeUnit(line[index + 2 ..]) orelse 0);
        if (std.unicode.utf16IsHighSurrogate(unit) and low_follows) {
            index += 6;
            continue;
        }
        try offsets.append(alloc, slash);
    }
    if (offsets.items.len == 0) return null;
    const text = try alloc.dupe(u8, line);
    for (offsets.items) |offset| @memcpy(text[offset .. offset + 6], "\\ufffd");
    return .{ .text = text, .offsets = offsets.items };
}

/// Reads one trimmed, non-empty line. Returns null when the line is not a
/// JSON object or is malformed; otherwise the caller checks is_assistant. A
/// line whose top-level `type` is "PLANNER_RESPONSE" is an Antigravity turn and
/// wins over any `message` object on the same line (SPEC "Antigravity lines").
/// A line that fails only because of lone-surrogate escapes is read again
/// with them rewritten (see Reader); the scan for them runs only on failure.
pub fn readTurn(alloc: Allocator, line: []const u8) ?Turn {
    if (readLine(alloc, line, &.{})) |turn| return turn else |_| {}
    const repaired = (rewriteLoneSurrogates(alloc, line) catch return null) orelse return null;
    return readLine(alloc, repaired.text, repaired.offsets) catch null;
}

// ─── Tests ───────────────────────────────────────────────────────────────────

fn turnFromJson(arena: *std.heap.ArenaAllocator, line: []const u8) ?Turn {
    return readTurn(arena.allocator(), line);
}

test "a Claude assistant line maps its message fields" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const turn = turnFromJson(&arena,
        \\{"timestamp":"2026-05-10T11:30:00Z","message":{"role":"assistant","id":"msg-1","model":"claude-opus-4-8","usage":{"input_tokens":5,"cache_creation":{"ephemeral_1h_input_tokens":6}}}}
    ).?;
    try std.testing.expect(turn.is_assistant);
    try std.testing.expectEqualStrings("msg-1", turn.message_id);
    try std.testing.expectEqualStrings("claude-opus-4-8", turn.model);
    try std.testing.expectEqualStrings("2026-05-10T11:30:00Z", turn.timestamp);
    try std.testing.expectEqual(@as(u64, 5), turn.usage.input_tokens);
    try std.testing.expectEqual(@as(u64, 6), turn.usage.cache_write_1h_tokens);
}

test "non-assistant and non-object lines are not turns" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    try std.testing.expect(!turnFromJson(&arena, "{\"message\":{\"role\":\"user\"}}").?.is_assistant);
    try std.testing.expect(!turnFromJson(&arena, "{\"role\":\"assistant\"}").?.is_assistant);
    try std.testing.expect(!turnFromJson(&arena, "{\"message\":\"assistant\"}").?.is_assistant);
    try std.testing.expect(turnFromJson(&arena, "[1]") == null);
    try std.testing.expect(turnFromJson(&arena, "{\"message\":") == null);
}

test "mistyped message members are skipped" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const turn = turnFromJson(&arena,
        \\{"timestamp":5,"message":{"role":3,"id":"","model":9,"usage":4,"other":{"a":1},"role":"assistant"},"extra":[1]}
    ).?;
    try std.testing.expect(turn.is_assistant);
    try std.testing.expectEqualStrings("", turn.message_id);
    try std.testing.expectEqualStrings("", turn.model);
    try std.testing.expectEqualStrings("", turn.timestamp);
}

test "usage fields are read leniently" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const turn = turnFromJson(&arena,
        \\{"message":{"role":"assistant","usage":{"input_tokens":1,"output_tokens":2.9,"cache_read_input_tokens":3,"cache_creation_input_tokens":4,"extra":"x","cache_creation":{"ephemeral_5m_input_tokens":5,"ephemeral_1h_input_tokens":6,"other":7},"server_tool_use":{"web_search_requests":8,"other":9}}}}
    ).?;
    const usage = turn.usage;
    try std.testing.expectEqual(@as(u64, 1), usage.input_tokens);
    try std.testing.expectEqual(@as(u64, 2), usage.output_tokens);
    try std.testing.expectEqual(@as(u64, 3), usage.cache_read_tokens);
    try std.testing.expectEqual(@as(u64, 4), usage.cache_write_tokens);
    try std.testing.expectEqual(@as(u64, 5), usage.cache_write_5m_tokens);
    try std.testing.expectEqual(@as(u64, 6), usage.cache_write_1h_tokens);
    try std.testing.expectEqual(@as(u64, 8), usage.web_search_requests);

    const mistyped = turnFromJson(&arena,
        \\{"message":{"role":"assistant","usage":{"input_tokens":"5","output_tokens":true,"cache_read_input_tokens":-1,"cache_creation":3,"server_tool_use":"x"}}}
    ).?;
    try std.testing.expectEqual(@as(u64, 0), mistyped.usage.input_tokens);
    try std.testing.expectEqual(@as(u64, 0), mistyped.usage.output_tokens);
    try std.testing.expectEqual(@as(u64, 0), mistyped.usage.cache_read_tokens);
    try std.testing.expectEqual(@as(u64, 0), mistyped.usage.cache_write_5m_tokens);
    try std.testing.expectEqual(@as(u64, 0), mistyped.usage.web_search_requests);

    const out_of_range = turnFromJson(&arena,
        \\{"message":{"role":"assistant","usage":{"input_tokens":1e300,"output_tokens":18446744073709551615}}}
    ).?;
    try std.testing.expectEqual(@as(u64, 0), out_of_range.usage.input_tokens);
    try std.testing.expectEqual(std.math.maxInt(u64), out_of_range.usage.output_tokens);
}

fn plannerLine(arena: *std.heap.ArenaAllocator, step_index_member: []const u8) !Turn {
    const line = try std.fmt.allocPrint(
        arena.allocator(),
        "{{\"type\":\"PLANNER_RESPONSE\",{s}\"created_at\":\"2026-05-10T11:30:00.000Z\",\"model\":\"carbon\"," ++
            "\"input_tokens\":1000,\"cache_read_tokens\":2000,\"cache_creation_tokens\":500,\"output_tokens\":100}}",
        .{step_index_member},
    );
    return turnFromJson(arena, line).?;
}

test "a PLANNER_RESPONSE line is an Antigravity assistant turn" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const turn = try plannerLine(&arena, "\"step_index\":0,");
    try std.testing.expect(turn.is_assistant and turn.is_antigravity);
    try std.testing.expectEqualStrings("agy-step:0", turn.message_id);
    try std.testing.expectEqualStrings("2026-05-10T11:30:00.000Z", turn.timestamp);
    try std.testing.expectEqualStrings("carbon", turn.model);
    try std.testing.expectEqual(@as(u64, 1000), turn.usage.input_tokens);
    try std.testing.expectEqual(@as(u64, 2000), turn.usage.cache_read_tokens);
    try std.testing.expectEqual(@as(u64, 500), turn.usage.cache_write_tokens);
    try std.testing.expectEqual(@as(u64, 100), turn.usage.output_tokens);
    try std.testing.expectEqual(@as(u64, 0), turn.usage.cache_write_5m_tokens);
    try std.testing.expectEqual(@as(u64, 0), turn.usage.cache_write_1h_tokens);
    try std.testing.expectEqual(@as(u64, 0), turn.usage.web_search_requests);
}

test "step_index renders as the message id only for integers and strings" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const cases = [_]struct { member: []const u8, expected: []const u8 }{
        .{ .member = "", .expected = "" },
        .{ .member = "\"step_index\":null,", .expected = "" },
        .{ .member = "\"step_index\":\"7\",", .expected = "agy-step:7" },
        .{ .member = "\"step_index\":7,", .expected = "agy-step:7" },
        .{ .member = "\"step_index\":\"\",", .expected = "agy-step:" },
        .{ .member = "\"step_index\":-3,", .expected = "agy-step:-3" },
        .{ .member = "\"step_index\":18446744073709551615,", .expected = "agy-step:18446744073709551615" },
        .{ .member = "\"step_index\":7.5,", .expected = "" },
        .{ .member = "\"step_index\":true,", .expected = "" },
        .{ .member = "\"step_index\":{\"a\":1},", .expected = "" },
        .{ .member = "\"step_index\":1,\"step_index\":2,", .expected = "agy-step:2" },
        .{ .member = "\"step_index\":1,\"step_index\":null,", .expected = "" },
    };
    for (cases) |case| {
        const turn = try plannerLine(&arena, case.member);
        try std.testing.expectEqualStrings(case.expected, turn.message_id);
    }
}

test "planner fields are coerced leniently and the type may come last" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const late_type = turnFromJson(&arena,
        \\{"step_index":4,"created_at":"2026-05-10T11:30:00Z","input_tokens":9,"type":"PLANNER_RESPONSE"}
    ).?;
    try std.testing.expect(late_type.is_antigravity);
    try std.testing.expectEqualStrings("agy-step:4", late_type.message_id);
    try std.testing.expectEqual(@as(u64, 9), late_type.usage.input_tokens);

    const lenient = turnFromJson(&arena,
        \\{"type":"PLANNER_RESPONSE","created_at":5,"model":7,"input_tokens":"3","cache_read_tokens":-1,"cache_creation_tokens":2.9,"output_tokens":true,"extra":[1]}
    ).?;
    try std.testing.expectEqualStrings("", lenient.timestamp);
    try std.testing.expectEqualStrings("", lenient.model);
    try std.testing.expectEqual(@as(u64, 0), lenient.usage.input_tokens);
    try std.testing.expectEqual(@as(u64, 0), lenient.usage.cache_read_tokens);
    try std.testing.expectEqual(@as(u64, 2), lenient.usage.cache_write_tokens);
    try std.testing.expectEqual(@as(u64, 0), lenient.usage.output_tokens);
}

test "a PLANNER_RESPONSE line ignores any message object and other types are not turns" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const overrides = turnFromJson(&arena,
        \\{"type":"PLANNER_RESPONSE","message":{"role":"user","id":"m"}}
    ).?;
    try std.testing.expect(overrides.is_assistant and overrides.message_id.len == 0);
    const other = turnFromJson(&arena,
        \\{"type":"USER_INPUT","step_index":1,"created_at":"2026-05-10T11:30:00Z"}
    ).?;
    try std.testing.expect(!other.is_assistant and !other.is_antigravity);
    try std.testing.expect(!turnFromJson(&arena, "{\"type\":5,\"created_at\":\"x\"}").?.is_antigravity);
}

test "a line is one JSON value followed only by whitespace" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const valid = "{\"timestamp\":\"2026-05-10T11:30:00Z\",\"message\":{\"role\":\"assistant\",\"id\":\"m\"}}";
    try std.testing.expect(turnFromJson(&arena, valid ++ " \t").?.is_assistant);
    try std.testing.expect(turnFromJson(&arena, valid ++ " xyz") == null);
    try std.testing.expect(turnFromJson(&arena, valid ++ "}") == null);
    try std.testing.expect(turnFromJson(&arena, valid ++ "{\"x\":1}") == null);
    try std.testing.expect(turnFromJson(&arena, valid ++ "[") == null);
}

fn withEscape(arena: *std.heap.ArenaAllocator, template: []const u8, escape: []const u8) ![]const u8 {
    return std.mem.replaceOwned(u8, arena.allocator(), template, "@", escape);
}

test "a lone surrogate escape counts only inside a value the reader skips" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const kept = [_][]const u8{
        \\{"message":{"role":"assistant","id":"m","content":"a@b","usage":{"input_tokens":7}}}
        ,
        \\{"message":{"role":"assistant","id":"m","content":{"k@":["@"]},"usage":{"input_tokens":7}}}
        ,
        \\{"toolUseResult":"@","message":{"role":"assistant","id":"m","usage":{"input_tokens":7}}}
        ,
        \\{"message":{"role":"assistant","id":"m","usage":{"input_tokens":7,"cache_creation":{"x":"@"}}}}
        ,
        \\{"message":{"role":"assistant","id":"m","model":{"k":{"k@":"@"},"j":["@"]},"usage":{"input_tokens":7}}}
        ,
        \\{"message":{"role":"assistant","id":"m","usage":{"input_tokens":7,"output_tokens":{"k@":1}}}}
        ,
    };
    for ([_][]const u8{ "\\ud800", "\\uDBFF", "\\udc00", "\\ud800\\u0041", "\\ud800\\ud800" }) |escape| {
        for (kept) |template| {
            const turn = turnFromJson(&arena, try withEscape(&arena, template, escape)).?;
            try std.testing.expect(turn.is_assistant);
            try std.testing.expectEqualStrings("m", turn.message_id);
            try std.testing.expectEqual(@as(u64, 7), turn.usage.input_tokens);
        }
    }
    const dropped = [_][]const u8{
        \\{"timestamp":"t@","message":{"role":"assistant","id":"m"}}
        ,
        \\{"message":{"role":"assistant","id":"m@"}}
        ,
        \\{"message":{"role":"assistant@","id":"m"}}
        ,
        \\{"message":{"role":"assistant","id":"m","model":"x@"}}
        ,
        \\{"x@":1,"message":{"role":"assistant","id":"m"}}
        ,
        \\{"message":{"x@":1,"role":"assistant","id":"m"}}
        ,
        \\{"message":{"role":"assistant","id":"m","usage":{"x@":1}}}
        ,
        \\{"message":{"role":"assistant","id":"m","usage":{"cache_creation":{"x@":1}}}}
        ,
        \\{"message":{"role":"assistant","id":"m","usage":{"server_tool_use":{"x@":1}}}}
        ,
        \\{"message":{"role":"assistant","id":"m","usage":"@"}}
        ,
        \\{"message":"@"}
        ,
        \\{"message":{"role":"assistant","id":"m","model":{"k@":1}}}
        ,
        \\{"timestamp":{"k@":1},"message":{"role":"assistant","id":"m"}}
        ,
        \\{"type":"PLANNER_RESPONSE","step_index":{"k@":1}}
        ,
        \\{"type":"PLANNER_RESPONSE","step_index":"@"}
        ,
        \\{"message":{"role":"assistant","id":"m","content":"@"}} x
        ,
    };
    for (dropped) |template| {
        try std.testing.expect(turnFromJson(&arena, try withEscape(&arena, template, "\\ud800")) == null);
    }
}

test "only a real lone-surrogate escape is rewritten" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    try std.testing.expect(try rewriteLoneSurrogates(alloc, "\"\\ud83e\\udd16 \\\\ud800 \\u0041 \\n\"") == null);
    try std.testing.expect(try rewriteLoneSurrogates(alloc, "\"\\ud8") == null);
    try std.testing.expect(try rewriteLoneSurrogates(alloc, "\"\\") == null);
    try std.testing.expect(try rewriteLoneSurrogates(alloc, "\"\\uzzzz\"") == null);
    const repaired = (try rewriteLoneSurrogates(alloc, "\"\\udc00\\ud800\\ud83e\\udd16\\ud800\"")).?;
    try std.testing.expectEqualStrings("\"\\ufffd\\ufffd\\ud83e\\udd16\\ufffd\"", repaired.text);
    try std.testing.expectEqualSlices(usize, &.{ 1, 7, 25 }, repaired.offsets);
    const truncated = (try rewriteLoneSurrogates(alloc, "\"\\ud800\\u")).?;
    try std.testing.expectEqualSlices(usize, &.{1}, truncated.offsets);
}
