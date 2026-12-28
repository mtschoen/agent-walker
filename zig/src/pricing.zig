// Price model for assistant turns, shared by cost mode, the events subcommand
// and pace-hourly so the rate table and cost formula live in exactly one
// place. Mirrors SPEC.md "Pricing", cpp/pricing.hpp and shared/pricing_model.py
// (the Python reference); the matchers are hand-written scanners over the
// lowercased model id, each a search anywhere in the id like re.search.

const std = @import("std");

pub const PriceRow = struct {
    input_rate: f64, // per MTok
    output_rate: f64, // per MTok
    cache_read_multiplier: f64, // of input_rate
};

pub const Usage = struct {
    input_tokens: u64 = 0,
    output_tokens: u64 = 0,
    cache_read_tokens: u64 = 0,
    cache_write_tokens: u64 = 0, // cache_creation_input_tokens
    cache_write_5m_tokens: u64 = 0, // cache_creation.ephemeral_5m_input_tokens
    cache_write_1h_tokens: u64 = 0, // cache_creation.ephemeral_1h_input_tokens
    web_search_requests: u64 = 0, // server_tool_use.web_search_requests
};

/// Flat charge per server-side web search request (billed $10 / 1,000), added
/// on top of token cost.
pub const WEB_SEARCH_COST_USD: f64 = 0.01;
const CACHE_READ_MULTIPLIER: f64 = 0.10;
const WRITE_MULTIPLIER_5M: f64 = 1.25;
const WRITE_MULTIPLIER_1H: f64 = 2.0;
const HAIKU_5_5_TIER_TOKENS: u64 = 100_000;

fn isDigit(byte: u8) bool {
    return byte >= '0' and byte <= '9';
}

fn isSeparator(byte: u8) bool { // [\s-]
    return switch (byte) {
        '-', ' ', '\t', '\n', '\r', 0x0c, 0x0b => true,
        else => false,
    };
}

fn contains(id: []const u8, needle: []const u8) bool {
    return std.mem.indexOf(u8, id, needle) != null;
}

/// Regex `$` (no MULTILINE): end of string, or just before a final newline.
fn atEnd(id: []const u8, position: usize) bool {
    return position == id.len or (position + 1 == id.len and id[position] == '\n');
}

/// `stem[-.]minor`, e.g. ("haiku-5", "5") for `haiku-5[-.]5`.
fn containsVersioned(id: []const u8, stem: []const u8, minor: []const u8) bool {
    var from: usize = 0;
    while (std.mem.indexOfPos(u8, id, from, stem)) |at| : (from = at + 1) {
        const next = at + stem.len;
        if (next < id.len and (id[next] == '-' or id[next] == '.') and
            std.mem.startsWith(u8, id[next + 1 ..], minor)) return true;
    }
    return false;
}

/// `(fable|mythos)-5[-.]minor`
fn isFableVersion(id: []const u8, minor: []const u8) bool {
    return containsVersioned(id, "fable-5", minor) or containsVersioned(id, "mythos-5", minor);
}

/// `sonnet-5(?:-|\[|$)`
fn isSonnet5(id: []const u8) bool {
    const stem = "sonnet-5";
    var from: usize = 0;
    while (std.mem.indexOfPos(u8, id, from, stem)) |at| : (from = at + 1) {
        const next = at + stem.len;
        if (atEnd(id, next) or id[next] == '-' or id[next] == '[') return true;
    }
    return false;
}

/// End position after `-v\d+(?::\d+)?` starting at `position`, or null.
fn bedrockVersionEnd(id: []const u8, position: usize) ?usize {
    if (!std.mem.startsWith(u8, id[position..], "-v")) return null;
    var cursor = position + 2;
    const digits_start = cursor;
    while (cursor < id.len and isDigit(id[cursor])) cursor += 1;
    if (cursor == digits_start) return null;
    if (cursor < id.len and id[cursor] == ':') {
        const after_colon = cursor + 1;
        var scan = after_colon;
        while (scan < id.len and isDigit(id[scan])) scan += 1;
        if (scan > after_colon) cursor = scan;
    }
    return cursor;
}

/// `(?:-(?:thinking|low|medium|high))?(?:\[|$)`, starting at position.
fn opus4End(id: []const u8, position: usize) bool {
    var end = position;
    for ([_][]const u8{ "-thinking", "-low", "-medium", "-high" }) |tier| {
        if (std.mem.startsWith(u8, id[position..], tier)) end = position + tier.len;
    }
    return atEnd(id, end) or id[end] == '[';
}

/// The tail after `opus-4`: `(?:[-.]1)?(?:[-@]\d{8})?(?:-v\d+(?::\d+)?)?`
/// followed by opus4End. Every optional group is
/// tried both taken and skipped (regex backtracking); candidates hold the
/// positions reachable after each stage.
fn opus4Tail(id: []const u8, position: usize) bool {
    var candidates: [8]usize = undefined;
    var count: usize = 0;
    candidates[count] = position;
    count += 1;
    if (std.mem.startsWith(u8, id[position..], "-1") or std.mem.startsWith(u8, id[position..], ".1")) {
        candidates[count] = position + 2;
        count += 1;
    }

    const after_dash_one = count;
    for (candidates[0..after_dash_one]) |at| {
        if (at < id.len and (id[at] == '-' or id[at] == '@')) {
            var digits: usize = 0;
            while (at + 1 + digits < id.len and digits < 8 and isDigit(id[at + 1 + digits])) digits += 1;
            if (digits == 8) {
                candidates[count] = at + 9;
                count += 1;
            }
        }
    }

    const after_date = count;
    for (candidates[0..after_date]) |at| {
        if (bedrockVersionEnd(id, at)) |version_end| {
            candidates[count] = version_end;
            count += 1;
        }
    }

    for (candidates[0..count]) |at| {
        if (opus4End(id, at)) return true;
    }
    return false;
}

/// `opus-4(?:[-.]1)?(?:[-@]\d{8})?(?:-v\d+(?::\d+)?)?
/// (?:-(?:thinking|low|medium|high))?(?:\[|$)`
fn isOpus4Exact(id: []const u8) bool {
    const stem = "opus-4";
    var from: usize = 0;
    while (std.mem.indexOfPos(u8, id, from, stem)) |at| : (from = at + 1) {
        if (opus4Tail(id, at + stem.len)) return true;
    }
    return false;
}

/// `gemini[\s-]*(?:\d+(?:\.\d+)?[\s-]*)?pro`
fn isGeminiPro(id: []const u8) bool {
    const stem = "gemini";
    var from: usize = 0;
    while (std.mem.indexOfPos(u8, id, from, stem)) |at| : (from = at + 1) {
        var cursor = at + stem.len;
        while (cursor < id.len and isSeparator(id[cursor])) cursor += 1;
        if (cursor < id.len and isDigit(id[cursor])) {
            while (cursor < id.len and isDigit(id[cursor])) cursor += 1;
            if (cursor + 1 < id.len and id[cursor] == '.' and isDigit(id[cursor + 1])) {
                cursor += 1;
                while (cursor < id.len and isDigit(id[cursor])) cursor += 1;
            }
            while (cursor < id.len and isSeparator(id[cursor])) cursor += 1;
        }
        if (std.mem.startsWith(u8, id[cursor..], "pro")) return true;
    }
    return false;
}

fn saturatingAdd(left: u64, right: u64) u64 {
    return left +| right;
}

/// Input + cache read + cache write; output never counts. The write side is
/// cache_creation_input_tokens when non-zero, else the 5m + 1h split.
pub fn promptTokens(usage: Usage) u64 {
    const write = if (usage.cache_write_tokens != 0)
        usage.cache_write_tokens
    else
        saturatingAdd(usage.cache_write_5m_tokens, usage.cache_write_1h_tokens);
    return saturatingAdd(saturatingAdd(usage.input_tokens, usage.cache_read_tokens), write);
}

const stack_id_capacity = 256;

/// First match wins, in the order of SPEC.md "Pricing". `model` may be any
/// case; `prompt_token_count` only matters for the Haiku 5.5 tier.
pub fn priceRow(model: []const u8, prompt_token_count: u64) PriceRow {
    var stack_buffer: [stack_id_capacity]u8 = undefined;
    if (model.len <= stack_id_capacity) {
        return priceRowForLowercase(std.ascii.lowerString(&stack_buffer, model), prompt_token_count);
    }
    // A model id longer than the stack buffer is not a real id, but it must
    // still price like the C++ reference, so lowercase it on the heap.
    const heap = std.heap.page_allocator;
    const lowered = heap.alloc(u8, model.len) catch return .{ .input_rate = 3.0, .output_rate = 15.0, .cache_read_multiplier = CACHE_READ_MULTIPLIER };
    defer heap.free(lowered);
    return priceRowForLowercase(std.ascii.lowerString(lowered, model), prompt_token_count);
}

fn priceRowForLowercase(id: []const u8, prompt_token_count: u64) PriceRow {
    const haiku_5_5 = containsVersioned(id, "haiku-5", "5");
    if (haiku_5_5 and prompt_token_count > HAIKU_5_5_TIER_TOKENS)
        return .{ .input_rate = 0.50, .output_rate = 2.50, .cache_read_multiplier = CACHE_READ_MULTIPLIER };
    if (isFableVersion(id, "2")) return .{ .input_rate = 8.0, .output_rate = 40.0, .cache_read_multiplier = 0.025 };
    if (isFableVersion(id, "1")) return .{ .input_rate = 10.0, .output_rate = 50.0, .cache_read_multiplier = 0.025 };
    if (containsVersioned(id, "opus-5", "5") or containsVersioned(id, "opus-5", "6")) return .{ .input_rate = 4.0, .output_rate = 20.0, .cache_read_multiplier = 0.05 };
    if (isOpus4Exact(id)) return .{ .input_rate = 15.0, .output_rate = 75.0, .cache_read_multiplier = CACHE_READ_MULTIPLIER };
    if (containsVersioned(id, "sonnet-5", "5") or containsVersioned(id, "sonnet-5", "6")) return .{ .input_rate = 2.0, .output_rate = 10.0, .cache_read_multiplier = 0.05 };
    if (isSonnet5(id)) return .{ .input_rate = 2.0, .output_rate = 10.0, .cache_read_multiplier = CACHE_READ_MULTIPLIER };
    if (haiku_5_5) return .{ .input_rate = 0.10, .output_rate = 0.50, .cache_read_multiplier = CACHE_READ_MULTIPLIER };
    if (contains(id, "haiku-3-5") or contains(id, "3-5-haiku"))
        return .{ .input_rate = 0.8, .output_rate = 4.0, .cache_read_multiplier = CACHE_READ_MULTIPLIER };
    if (contains(id, "carbon")) return .{ .input_rate = 8.0, .output_rate = 40.0, .cache_read_multiplier = CACHE_READ_MULTIPLIER };
    if (contains(id, "neon") or contains(id, "orchestrator") or isGeminiPro(id))
        return .{ .input_rate = 3.0, .output_rate = 15.0, .cache_read_multiplier = CACHE_READ_MULTIPLIER };
    if (contains(id, "argon")) return .{ .input_rate = 2.0, .output_rate = 10.0, .cache_read_multiplier = CACHE_READ_MULTIPLIER };
    if (contains(id, "hydrogen") or contains(id, "flash"))
        return .{ .input_rate = 0.50, .output_rate = 2.50, .cache_read_multiplier = CACHE_READ_MULTIPLIER };
    if (contains(id, "fable") or contains(id, "mythos"))
        return .{ .input_rate = 10.0, .output_rate = 50.0, .cache_read_multiplier = CACHE_READ_MULTIPLIER };
    if (contains(id, "opus")) return .{ .input_rate = 5.0, .output_rate = 25.0, .cache_read_multiplier = CACHE_READ_MULTIPLIER };
    if (contains(id, "haiku")) return .{ .input_rate = 1.0, .output_rate = 5.0, .cache_read_multiplier = CACHE_READ_MULTIPLIER };
    return .{ .input_rate = 3.0, .output_rate = 15.0, .cache_read_multiplier = CACHE_READ_MULTIPLIER }; // sonnet or unknown
}

pub fn costFor(usage: Usage, model: []const u8) f64 {
    const row = priceRow(model, promptTokens(usage));
    const weighted_writes: f64 = if (usage.cache_write_5m_tokens != 0 or usage.cache_write_1h_tokens != 0)
        @as(f64, @floatFromInt(usage.cache_write_5m_tokens)) * WRITE_MULTIPLIER_5M +
            @as(f64, @floatFromInt(usage.cache_write_1h_tokens)) * WRITE_MULTIPLIER_1H
    else
        @as(f64, @floatFromInt(usage.cache_write_tokens)) * WRITE_MULTIPLIER_5M;
    const token_cost = (@as(f64, @floatFromInt(usage.input_tokens)) * row.input_rate +
        @as(f64, @floatFromInt(usage.cache_read_tokens)) * (row.input_rate * row.cache_read_multiplier) +
        @as(f64, @floatFromInt(usage.output_tokens)) * row.output_rate) / 1_000_000.0 +
        weighted_writes * row.input_rate / 1_000_000.0;
    return token_cost + @as(f64, @floatFromInt(usage.web_search_requests)) * WEB_SEARCH_COST_USD;
}

/// Quota pool a model id belongs to, by case-insensitive substring (ASCII
/// folding only, per SPEC). The 3p list is tried before the gemini list.
/// Mirrors shared/pricing_model.py pool_for_model.
pub const Pool = enum { none, gemini, third_party };

const third_party_needles = [_][]const u8{ "claude", "opus", "sonnet", "haiku", "fable", "mythos" };
const gemini_needles = [_][]const u8{ "gemini", "orchestrator", "carbon", "neon", "argon", "hydrogen", "flash" };

fn containsAnyFolded(text: []const u8, needles: []const []const u8) bool {
    for (needles) |needle| {
        if (std.ascii.findIgnoreCase(text, needle) != null) return true;
    }
    return false;
}

pub fn poolForModel(model: []const u8) Pool {
    if (containsAnyFolded(model, &third_party_needles)) return .third_party;
    if (containsAnyFolded(model, &gemini_needles)) return .gemini;
    return .none;
}

// ─── Tests ───────────────────────────────────────────────────────────────────

const million: u64 = 1_000_000;

const CostCase = struct { model: []const u8, usage: Usage, expected: f64 };

// Task 2's table (COST_CASES in ci/test_pricing_model.py), row for row.
const cost_cases = [_]CostCase{
    .{ .model = "claude-fable-5-2", .usage = .{ .input_tokens = 1000, .cache_read_tokens = million, .output_tokens = 1000 }, .expected = 0.248 },
    .{ .model = "claude-mythos-5.1", .usage = .{ .cache_read_tokens = million }, .expected = 0.25 },
    .{ .model = "claude-fable-5", .usage = .{ .cache_read_tokens = million }, .expected = 1.0 },
    .{ .model = "claude-opus-5-5", .usage = .{ .input_tokens = million }, .expected = 4.0 },
    .{ .model = "claude-opus-5-5", .usage = .{ .cache_read_tokens = million }, .expected = 0.2 },
    .{ .model = "claude-opus-5-6", .usage = .{ .input_tokens = million }, .expected = 4.0 },
    .{ .model = "claude-opus-5-6", .usage = .{ .cache_read_tokens = million }, .expected = 0.2 },
    .{ .model = "claude-opus-4-20250514", .usage = .{ .input_tokens = million }, .expected = 15.0 },
    .{ .model = "claude-opus-4-1", .usage = .{ .input_tokens = million }, .expected = 15.0 },
    .{ .model = "claude-opus-4-1-v1:0", .usage = .{ .input_tokens = million }, .expected = 15.0 },
    .{ .model = "claude-opus-4[1m]", .usage = .{ .input_tokens = million }, .expected = 15.0 },
    .{ .model = "claude-opus-4-5", .usage = .{ .input_tokens = million }, .expected = 5.0 },
    .{ .model = "claude-opus-4-8", .usage = .{ .input_tokens = million }, .expected = 5.0 },
    .{ .model = "claude-sonnet-5", .usage = .{ .input_tokens = million }, .expected = 2.0 },
    .{ .model = "claude-sonnet-5-5", .usage = .{ .cache_read_tokens = million }, .expected = 0.1 },
    .{ .model = "claude-sonnet-5-6", .usage = .{ .cache_read_tokens = million }, .expected = 0.1 },
    .{ .model = "claude-sonnet-4-5", .usage = .{ .input_tokens = million }, .expected = 3.0 },
    .{ .model = "claude-haiku-5-5", .usage = .{ .input_tokens = 100_000 }, .expected = 0.01 },
    .{ .model = "claude-haiku-5-5", .usage = .{ .input_tokens = 100_001 }, .expected = 0.0500005 },
    .{ .model = "claude-haiku-5-5", .usage = .{ .input_tokens = 1, .cache_read_tokens = 100_000 }, .expected = 0.0050005 },
    .{ .model = "claude-3-5-haiku-20241022", .usage = .{ .input_tokens = million }, .expected = 0.8 },
    .{ .model = "claude-haiku-4-5", .usage = .{ .input_tokens = million }, .expected = 1.0 },
    .{ .model = "carbon-1", .usage = .{ .input_tokens = million }, .expected = 8.0 },
    .{ .model = "gemini-3.5-pro", .usage = .{ .input_tokens = million }, .expected = 3.0 },
    .{ .model = "gemini 3 pro", .usage = .{ .input_tokens = million }, .expected = 3.0 },
    .{ .model = "gemini-pro", .usage = .{ .input_tokens = million }, .expected = 3.0 },
    .{ .model = "neon", .usage = .{ .input_tokens = million }, .expected = 3.0 },
    .{ .model = "argon-2", .usage = .{ .input_tokens = million }, .expected = 2.0 },
    .{ .model = "gemini-3-flash", .usage = .{ .input_tokens = million }, .expected = 0.5 },
    .{ .model = "mystery-model", .usage = .{ .input_tokens = million }, .expected = 3.0 },
    .{ .model = "claude-sonnet-4-6", .usage = .{ .cache_write_1h_tokens = million }, .expected = 6.0 },
    .{ .model = "claude-sonnet-4-6", .usage = .{ .cache_write_5m_tokens = million }, .expected = 3.75 },
    .{ .model = "claude-sonnet-4-6", .usage = .{ .cache_write_tokens = million }, .expected = 3.75 },
    .{ .model = "claude-sonnet-4-6", .usage = .{ .cache_write_tokens = million, .cache_write_1h_tokens = 400_000 }, .expected = 2.4 },
    .{ .model = "claude-sonnet-4-6", .usage = .{ .web_search_requests = 3 }, .expected = 0.03 },
};

test "core: price table matches the Python reference rows" {
    for (cost_cases) |case| {
        try std.testing.expectApproxEqAbs(case.expected, costFor(case.usage, case.model), 1e-9);
    }
}

fn inputRate(model: []const u8) f64 {
    return priceRow(model, 0).input_rate;
}

test "core: priceRow covers every family row and the sonnet default" {
    try std.testing.expectEqual(@as(f64, 8.0), inputRate("claude-fable-5.2"));
    try std.testing.expectEqual(@as(f64, 10.0), inputRate("mythos-5-1"));
    try std.testing.expectEqual(@as(f64, 4.0), inputRate("claude-opus-5.5"));
    try std.testing.expectEqual(@as(f64, 2.0), inputRate("claude-sonnet-5[1m]"));
    try std.testing.expectEqual(@as(f64, 2.0), inputRate("claude-sonnet-5\n"));
    try std.testing.expectEqual(@as(f64, 3.0), inputRate("claude-sonnet-50"));
    try std.testing.expectEqual(@as(f64, 0.10), inputRate("claude-haiku-5.5"));
    try std.testing.expectEqual(@as(f64, 0.8), inputRate("claude-3-5-haiku"));
    try std.testing.expectEqual(@as(f64, 0.8), inputRate("haiku-3-5"));
    try std.testing.expectEqual(@as(f64, 3.0), inputRate("orchestrator-1"));
    try std.testing.expectEqual(@as(f64, 0.5), inputRate("hydrogen"));
    try std.testing.expectEqual(@as(f64, 10.0), inputRate("claude-fable-4"));
    try std.testing.expectEqual(@as(f64, 10.0), inputRate("claude-mythos"));
    try std.testing.expectEqual(@as(f64, 5.0), inputRate("claude-opus-4-1-5"));
    try std.testing.expectEqual(@as(f64, 1.0), inputRate("claude-3-haiku"));
    try std.testing.expectEqual(@as(f64, 0.5), inputRate("gemini-3-flash"));
    try std.testing.expectEqual(@as(f64, 5.0), inputRate("CLAUDE-OPUS-4-5"));
    // Cache-read multipliers for the discounted rows.
    try std.testing.expectEqual(@as(f64, 0.025), priceRow("fable-5-2", 0).cache_read_multiplier);
    try std.testing.expectEqual(@as(f64, 0.05), priceRow("opus-5-5", 0).cache_read_multiplier);
    for ([_][]const u8{ "claude-opus-5.6", "claude-opus-5-6-20261201", "claude-opus-5-6[1m]" }) |model| {
        try std.testing.expectEqual(@as(f64, 4.0), inputRate(model));
        try std.testing.expectEqual(@as(f64, 0.05), priceRow(model, 0).cache_read_multiplier);
    }
    for ([_][]const u8{ "claude-sonnet-5.6", "claude-sonnet-5-6-20261201", "claude-sonnet-5-6[1m]" }) |model| {
        try std.testing.expectEqual(@as(f64, 2.0), inputRate(model));
        try std.testing.expectEqual(@as(f64, 0.05), priceRow(model, 0).cache_read_multiplier);
    }
    // The Haiku 5.5 tier flips on prompt tokens, not on the model alone.
    try std.testing.expectEqual(@as(f64, 0.50), priceRow("haiku-5-5", 100_001).input_rate);
    try std.testing.expectEqual(@as(f64, 0.10), priceRow("haiku-5-5", 100_000).input_rate);
}

test "core: model ids longer than the stack buffer still price" {
    const heap = std.testing.allocator;
    const padding = try heap.alloc(u8, stack_id_capacity + 10);
    defer heap.free(padding);
    @memset(padding, 'x');
    const long_id = try std.mem.concat(heap, u8, &.{ padding, "-OPUS-5-5" });
    defer heap.free(long_id);
    try std.testing.expectEqual(@as(f64, 4.0), inputRate(long_id));
}

test "core: opus 4 matcher mirrors the regex" {
    const accepted = [_][]const u8{
        "claude-opus-4",            "claude-opus-4-1",
        "claude-opus-4-20250514",   "claude-opus-4-1-20250805",
        "claude-opus-4-1-v1:0",     "claude-opus-4@20250514",
        "claude-opus-4[1m]",        "anthropic.claude-opus-4-20250514-v1:0",
        "claude-opus-4-v2",         "claude-opus-4-5 claude-opus-4",
        "claude-opus-4\n",          "claude-opus-4.1",
        "claude-opus-4.1-thinking", "claude-opus-4-thinking",
    };
    for (accepted) |model| try std.testing.expect(isOpus4Exact(model));
    const rejected = [_][]const u8{
        "claude-opus-4-5",                 "claude-opus-4-6",
        "claude-opus-4-1-5",               "claude-opus-40",
        "claude-opus-4-",                  "claude-opus-4-2025",
        "claude-opus-4-202505141",         "claude-opus-4-v",
        "claude-opus-4-v1:",               "claude-opus-4-1x",
        "claude-opus-4-5 claude-opus-4-5", "claude-opus-4.5",
        "claude-opus-4.10",                "claude-opus-4-thinkingx",
    };
    for (rejected) |model| try std.testing.expect(!isOpus4Exact(model));
}

test "core: gemini pro matcher mirrors the regex" {
    // Row 10 and the sonnet default share a rate, so test the scanner itself.
    const accepted = [_][]const u8{
        "gemini-pro",       "gemini pro",          "gemini-3-pro",
        "gemini 3.5 pro",   "gemini-3.5-pro",      "gemini3pro",
        "gemini--  3 -pro", "gemini-x gemini-pro", "gemini-10.25pro",
    };
    for (accepted) |model| try std.testing.expect(isGeminiPro(model));
    const rejected = [_][]const u8{
        "gemini",       "gemini-",        "gemini-3",
        "gemini-3.",    "gemini-3.pro",   "gemini-3.5.pro",
        "gemini-ultra", "gemini-3-flash",
    };
    for (rejected) |model| try std.testing.expect(!isGeminiPro(model));
}

test "core: prompt tokens split, prefer the total write, and saturate" {
    var usage: Usage = .{
        .input_tokens = 1,
        .cache_read_tokens = 2,
        .output_tokens = 1000,
        .cache_write_5m_tokens = 4,
        .cache_write_1h_tokens = 8,
    };
    try std.testing.expectEqual(@as(u64, 15), promptTokens(usage));
    usage.cache_write_tokens = 16;
    try std.testing.expectEqual(@as(u64, 19), promptTokens(usage));
    usage.input_tokens = std.math.maxInt(u64);
    try std.testing.expectEqual(std.math.maxInt(u64), promptTokens(usage));
    const huge_split: Usage = .{ .cache_write_5m_tokens = std.math.maxInt(u64), .cache_write_1h_tokens = 1 };
    try std.testing.expectEqual(std.math.maxInt(u64), promptTokens(huge_split));
    try std.testing.expectEqual(@as(f64, 0.50), priceRow("haiku-5-5", promptTokens(huge_split)).input_rate);
}

test "core: poolForModel folds ASCII case and tries 3p before gemini" {
    try std.testing.expectEqual(Pool.third_party, poolForModel("Claude-Opus-5-5"));
    try std.testing.expectEqual(Pool.gemini, poolForModel("Gemini-3-Pro"));
    try std.testing.expectEqual(Pool.none, poolForModel("gpt-9"));
    try std.testing.expectEqual(Pool.none, poolForModel(""));
    try std.testing.expectEqual(Pool.third_party, poolForModel("mythos"));
    try std.testing.expectEqual(Pool.gemini, poolForModel("FLASH"));
    try std.testing.expectEqual(Pool.gemini, poolForModel("x-neon-y"));
    try std.testing.expectEqual(Pool.third_party, poolForModel("gemini-claude"));
    try std.testing.expectEqual(Pool.none, poolForModel("clau"));
    try std.testing.expectEqual(Pool.none, poolForModel("clauXde"));
}
