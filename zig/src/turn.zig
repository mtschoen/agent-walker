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

/// Reads a message.usage object leniently per field (SPEC "Lenient per-field
/// parsing"), including the nested cache_creation and server_tool_use objects.
/// A nested key that is not an object prices as zero, as in the Python model.
fn readUsage(scanner: *std.json.Scanner, alloc: Allocator) !pricing.Usage {
    var usage: pricing.Usage = .{};
    while (try main.parseObjectKey(scanner, alloc)) |key| {
        if (std.mem.eql(u8, key, "cache_creation")) {
            usage.cache_write_5m_tokens = 0;
            usage.cache_write_1h_tokens = 0;
            if (!try main.enterObject(scanner)) continue;
            while (try main.parseObjectKey(scanner, alloc)) |nested| {
                if (std.mem.eql(u8, nested, "ephemeral_5m_input_tokens")) {
                    usage.cache_write_5m_tokens = try main.parseU64Value(scanner, alloc);
                } else if (std.mem.eql(u8, nested, "ephemeral_1h_input_tokens")) {
                    usage.cache_write_1h_tokens = try main.parseU64Value(scanner, alloc);
                } else {
                    try scanner.skipValue();
                }
            }
        } else if (std.mem.eql(u8, key, "server_tool_use")) {
            usage.web_search_requests = 0;
            if (!try main.enterObject(scanner)) continue;
            while (try main.parseObjectKey(scanner, alloc)) |nested| {
                if (std.mem.eql(u8, nested, "web_search_requests")) {
                    usage.web_search_requests = try main.parseU64Value(scanner, alloc);
                } else {
                    try scanner.skipValue();
                }
            }
        } else if (std.mem.eql(u8, key, "input_tokens")) {
            usage.input_tokens = try main.parseU64Value(scanner, alloc);
        } else if (std.mem.eql(u8, key, "output_tokens")) {
            usage.output_tokens = try main.parseU64Value(scanner, alloc);
        } else if (std.mem.eql(u8, key, "cache_read_input_tokens")) {
            usage.cache_read_tokens = try main.parseU64Value(scanner, alloc);
        } else if (std.mem.eql(u8, key, "cache_creation_input_tokens")) {
            usage.cache_write_tokens = try main.parseU64Value(scanner, alloc);
        } else {
            try scanner.skipValue();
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

fn readMessage(scanner: *std.json.Scanner, alloc: Allocator, out: *ClaudeMessage) !void {
    while (try main.parseObjectKey(scanner, alloc)) |key| {
        if (std.mem.eql(u8, key, "role")) {
            if (try main.parseStringValue(scanner, alloc)) |role| out.role_assistant = std.mem.eql(u8, role, "assistant");
        } else if (std.mem.eql(u8, key, "id")) {
            if (try main.parseStringValue(scanner, alloc)) |id| {
                if (id.len > 0) out.message_id = id;
            }
        } else if (std.mem.eql(u8, key, "model")) {
            if (try main.parseStringValue(scanner, alloc)) |model| out.model = model;
        } else if (std.mem.eql(u8, key, "usage")) {
            if (!try main.enterObject(scanner)) continue;
            out.usage = try readUsage(scanner, alloc);
        } else {
            try scanner.skipValue();
        }
    }
}

/// Renders a JSON integer or string step_index as its text, like Python's
/// f"{value}" for those two types. Floats, booleans, nulls, objects and arrays
/// render nothing (the SPEC is silent on them, so they count as no id).
fn readStepIndex(scanner: *std.json.Scanner, alloc: Allocator) !?[]const u8 {
    switch (try scanner.peekNextTokenType()) {
        .number => {
            const token = try scanner.nextAlloc(alloc, .alloc_if_needed);
            const slice: []const u8 = switch (token) {
                .number, .allocated_number => |text| text,
                else => return null,
            };
            if (std.fmt.parseInt(i64, slice, 10)) |signed| {
                return try std.fmt.allocPrint(alloc, "{d}", .{signed});
            } else |_| {}
            if (std.fmt.parseInt(u64, slice, 10)) |unsigned| {
                return try std.fmt.allocPrint(alloc, "{d}", .{unsigned});
            } else |_| {}
            return null;
        },
        .string => return try main.parseStringValue(scanner, alloc),
        else => {
            try scanner.skipValue();
            return null;
        },
    }
}

/// Reads one line as a single JSON object followed only by whitespace
/// (SPEC "Line-level"); any other document fails with an error.
fn readLine(alloc: Allocator, line: []const u8) !?Turn {
    var scanner = std.json.Scanner.initCompleteInput(alloc, line);
    defer scanner.deinit();
    if (!try main.enterObject(&scanner)) return null;

    var claude_timestamp: []const u8 = "";
    var claude: ClaudeMessage = .{};
    var message_seen = false;

    var planner = false;
    var planner_timestamp: []const u8 = "";
    var planner_model: []const u8 = "";
    var planner_usage: pricing.Usage = .{};
    var step_index_text: ?[]const u8 = null;

    while (try main.parseObjectKey(&scanner, alloc)) |key| {
        if (std.mem.eql(u8, key, "timestamp")) {
            if (try main.parseStringValue(&scanner, alloc)) |timestamp| claude_timestamp = timestamp;
        } else if (std.mem.eql(u8, key, "message")) {
            if (!try main.enterObject(&scanner)) continue;
            message_seen = true;
            try readMessage(&scanner, alloc, &claude);
        } else if (std.mem.eql(u8, key, "type")) {
            if (try main.parseStringValue(&scanner, alloc)) |kind| planner = std.mem.eql(u8, kind, "PLANNER_RESPONSE");
        } else if (std.mem.eql(u8, key, "created_at")) {
            if (try main.parseStringValue(&scanner, alloc)) |created_at| planner_timestamp = created_at;
        } else if (std.mem.eql(u8, key, "step_index")) {
            step_index_text = try readStepIndex(&scanner, alloc);
        } else if (std.mem.eql(u8, key, "model")) {
            if (try main.parseStringValue(&scanner, alloc)) |model| planner_model = model;
        } else if (std.mem.eql(u8, key, "input_tokens")) {
            planner_usage.input_tokens = try main.parseU64Value(&scanner, alloc);
        } else if (std.mem.eql(u8, key, "cache_read_tokens")) {
            planner_usage.cache_read_tokens = try main.parseU64Value(&scanner, alloc);
        } else if (std.mem.eql(u8, key, "cache_creation_tokens")) {
            planner_usage.cache_write_tokens = try main.parseU64Value(&scanner, alloc);
        } else if (std.mem.eql(u8, key, "output_tokens")) {
            planner_usage.output_tokens = try main.parseU64Value(&scanner, alloc);
        } else {
            try scanner.skipValue();
        }
    }

    // After the top-level object only whitespace may follow: the scanner
    // returns end_of_document then, and a SyntaxError for anything else.
    if ((try scanner.next()) != .end_of_document) return error.SyntaxError;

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

/// Reads one trimmed, non-empty line. Returns null when the line is not a
/// JSON object or is malformed; otherwise the caller checks is_assistant. A
/// line whose top-level `type` is "PLANNER_RESPONSE" is an Antigravity turn and
/// wins over any `message` object on the same line (SPEC "Antigravity lines").
pub fn readTurn(alloc: Allocator, line: []const u8) ?Turn {
    return readLine(alloc, line) catch null;
}

// ─── Tests ───────────────────────────────────────────────────────────────────

fn turnFromJson(arena: *std.heap.ArenaAllocator, line: []const u8) ?Turn {
    return readTurn(arena.allocator(), line);
}

test "core: a Claude assistant line maps its message fields" {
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

test "core: non-assistant and non-object lines are not turns" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    try std.testing.expect(!turnFromJson(&arena, "{\"message\":{\"role\":\"user\"}}").?.is_assistant);
    try std.testing.expect(!turnFromJson(&arena, "{\"role\":\"assistant\"}").?.is_assistant);
    try std.testing.expect(!turnFromJson(&arena, "{\"message\":\"assistant\"}").?.is_assistant);
    try std.testing.expect(turnFromJson(&arena, "[1]") == null);
    try std.testing.expect(turnFromJson(&arena, "{\"message\":") == null);
}

test "core: mistyped message members are skipped" {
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

test "core: usage fields are read leniently" {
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

test "core: a PLANNER_RESPONSE line is an Antigravity assistant turn" {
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

test "core: step_index renders as the message id only for integers and strings" {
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

test "core: planner fields are coerced leniently and the type may come last" {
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

test "core: a PLANNER_RESPONSE line ignores any message object and other types are not turns" {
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

test "core: a line is one JSON value followed only by whitespace" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const valid = "{\"timestamp\":\"2026-05-10T11:30:00Z\",\"message\":{\"role\":\"assistant\",\"id\":\"m\"}}";
    try std.testing.expect(turnFromJson(&arena, valid ++ " \t").?.is_assistant);
    try std.testing.expect(turnFromJson(&arena, valid ++ " xyz") == null);
    try std.testing.expect(turnFromJson(&arena, valid ++ "}") == null);
    try std.testing.expect(turnFromJson(&arena, valid ++ "{\"x\":1}") == null);
    try std.testing.expect(turnFromJson(&arena, valid ++ "[") == null);
}
