// One transcript line read into a turn. Shared by cost (main.zig), events
// (events.zig) and pace-hourly (pace_hourly.zig) so every mode accepts the
// same lines. Mirrors cpp/turn.hpp.

const std = @import("std");
const Allocator = std.mem.Allocator;
const main = @import("main.zig");
const pricing = @import("pricing.zig");

/// String members point into the line buffer, or into `alloc` when the JSON
/// string carried escapes; both outlive the call. Empty message_id /
/// timestamp / model mean absent.
pub const Turn = struct {
    message_id: []const u8 = "",
    timestamp: []const u8 = "",
    model: []const u8 = "",
    usage: pricing.Usage = .{},
    is_assistant: bool = false,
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

fn readLine(alloc: Allocator, line: []const u8) !?Turn {
    var scanner = std.json.Scanner.initCompleteInput(alloc, line);
    defer scanner.deinit();
    if (!try main.enterObject(&scanner)) return null;

    var claude_timestamp: []const u8 = "";
    var claude: ClaudeMessage = .{};
    var message_seen = false;

    while (try main.parseObjectKey(&scanner, alloc)) |key| {
        if (std.mem.eql(u8, key, "timestamp")) {
            if (try main.parseStringValue(&scanner, alloc)) |timestamp| claude_timestamp = timestamp;
        } else if (std.mem.eql(u8, key, "message")) {
            if (!try main.enterObject(&scanner)) continue;
            message_seen = true;
            try readMessage(&scanner, alloc, &claude);
        } else {
            try scanner.skipValue();
        }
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
/// JSON object or is malformed; otherwise the caller checks is_assistant.
pub fn readTurn(alloc: Allocator, line: []const u8) ?Turn {
    return readLine(alloc, line) catch null;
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
