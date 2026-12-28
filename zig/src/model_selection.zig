// SPEC.md "Antigravity model selection": a planner turn that names no model
// takes the latest selection earlier in the same transcript.

const std = @import("std");
const Allocator = std.mem.Allocator;
const main = @import("main.zig");
const turn_reader = @import("turn.zig");

/// Byte prefilter; free of characters a JSON writer may escape.
const MARKER = "USER_SETTINGS_CHANGE";
const TAG = "<USER_SETTINGS_CHANGE>";
const NOTICE = "The user changed setting `Model Selection` from ";
const ASCII_WHITESPACE = " \t\n\r\x0b\x0c";

/// Reads the lines of one transcript file, in order. The selected model is
/// allocated from the `alloc` of the read that saw it and is never freed, so
/// pass an arena that outlives the file.
pub const TurnReader = struct {
    selected: []const u8 = "",

    pub fn read(self: *TurnReader, alloc: Allocator, line: []const u8) ?turn_reader.Turn {
        if (selectedModel(alloc, line) catch null) |model| {
            self.selected = model;
            return null;
        }
        var turn = turn_reader.readTurn(alloc, line) orelse return null;
        if (turn.is_antigravity and turn.model.len == 0) turn.model = self.selected;
        return turn;
    }
};

/// The model id a settings-change line selects: "Gemini 4 Neon (High)" is
/// "gemini-4-neon-high". Other lines give null or an error.
fn selectedModel(alloc: Allocator, line: []const u8) !?[]const u8 {
    if (std.mem.indexOf(u8, line, MARKER) == null) return null;
    var scanner = std.json.Scanner.initCompleteInput(alloc, line);
    defer scanner.deinit();
    if (!try main.enterObject(&scanner)) return null;
    var kind: []const u8 = "";
    var content: []const u8 = "";
    while (try main.parseObjectKey(&scanner, alloc)) |key| {
        if (std.mem.eql(u8, key, "type")) {
            kind = try main.parseStringValue(&scanner, alloc) orelse "";
        } else if (std.mem.eql(u8, key, "content")) {
            content = try main.parseStringValue(&scanner, alloc) orelse "";
        } else {
            try scanner.skipValue();
        }
    }
    if ((try scanner.next()) != .end_of_document) return null;
    if (!std.mem.eql(u8, kind, "USER_INPUT") or std.mem.indexOf(u8, content, TAG) == null) return null;
    return modelFromNotice(alloc, content);
}

fn modelFromNotice(alloc: Allocator, content: []const u8) !?[]const u8 {
    const start = std.mem.indexOf(u8, content, NOTICE) orelse return null;
    const change = content[start + NOTICE.len ..];
    const separator = std.mem.indexOf(u8, change, " to ") orelse return null;
    var target = change[separator + " to ".len ..];
    if (std.mem.indexOf(u8, target, "\n")) |end| target = target[0..end];
    if (std.mem.indexOf(u8, target, ". ")) |end| target = target[0..end];
    target = std.mem.trim(u8, target, ASCII_WHITESPACE);
    if (std.mem.endsWith(u8, target, ".")) target = target[0 .. target.len - 1];
    if (std.mem.eql(u8, target, "None")) return null;

    var model: std.ArrayList(u8) = .empty;
    var words = std.mem.tokenizeAny(u8, target, ASCII_WHITESPACE ++ "()");
    while (words.next()) |word| {
        if (model.items.len > 0) try model.append(alloc, '-');
        for (word) |character| try model.append(alloc, std.ascii.toLower(character));
    }
    return if (model.items.len > 0) model.items else null;
}

// ─── Tests ───────────────────────────────────────────────────────────────────

fn changeLine(alloc: Allocator, kind: []const u8, target: []const u8) ![]const u8 {
    return std.fmt.allocPrint(alloc, "{{\"type\":\"{s}\",\"content\":\"{s}\\n{s}None to {s}\"}}", .{ kind, TAG, NOTICE, target });
}

test "core: display names become model ids" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    const cases = [_][2][]const u8{
        .{ "Gemini 4 Hydrogen (Medium). More.", "gemini-4-hydrogen-medium" },
        .{ "Gemini 3.5 Flash (High).", "gemini-3.5-flash-high" },
        .{ "Claude Opus 5.5", "claude-opus-5.5" },
    };
    for (cases) |case| {
        const model = try selectedModel(alloc, try changeLine(alloc, "USER_INPUT", case[0]));
        try std.testing.expectEqualStrings(case[1], model.?);
    }
    for ([_][]const u8{ "None.", "()", "" }) |target| {
        try std.testing.expect(try selectedModel(alloc, try changeLine(alloc, "USER_INPUT", target)) == null);
    }
}

test "core: the selection fills only a missing planner model" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    var reader: TurnReader = .{};
    const unnamed = "{\"type\":\"PLANNER_RESPONSE\"}";
    for ([_][]const u8{
        try changeLine(alloc, "PLANNER_RESPONSE", "Carbon"),
        "[\"USER_SETTINGS_CHANGE\"]",
        "{\"type\":\"USER_INPUT\",\"content\":7,\"note\":\"USER_SETTINGS_CHANGE\"}",
        "{\"type\":\"USER_INPUT\",\"content\":\"<USER_SETTINGS_CHANGE> nothing changed\"}",
    }) |other| {
        _ = reader.read(alloc, other);
    }
    try std.testing.expectEqualStrings("", reader.read(alloc, unnamed).?.model);
    try std.testing.expect(reader.read(alloc, try changeLine(alloc, "USER_INPUT", "Neon")) == null);
    try std.testing.expectEqualStrings("neon", reader.read(alloc, unnamed).?.model);
    try std.testing.expectEqualStrings("carbon", reader.read(alloc, "{\"type\":\"PLANNER_RESPONSE\",\"model\":\"carbon\"}").?.model);
}
