// Price model for assistant turns, shared by cost mode (cost_walk.hpp) and the
// events subcommand (events.cpp) so the rate table and cost formula live in
// exactly one place. Mirrors SPEC.md "Pricing" and shared/pricing_model.py
// (the Python reference); the matchers are hand-written scanners over the
// lowercased model id, each a search anywhere in the id like re.search.

#ifndef WALKER_PRICING_HPP
#define WALKER_PRICING_HPP

#include <algorithm>
#include <array>
#include <cctype>
#include <cstdint>
#include <string>
#include <string_view>

#include <simdjson.h>

namespace walker {

// SPEC.md "Lenient per-field parsing": a token-count field accepts any JSON
// number, truncated toward zero; values outside [0, 2^64) and non-number
// tokens are treated as absent (0). simdjson scalar getters do not consume
// the value on a type mismatch, so the double fallback re-reads it safely.
inline uint64_t lenient_count(simdjson::ondemand::value value) {
    uint64_t whole = 0;
    if (value.get_uint64().get(whole) == simdjson::SUCCESS)
        return whole;
    double numeric = 0.0;
    if (value.get_double().get(numeric) == simdjson::SUCCESS &&
        numeric >= 0.0 && numeric < 18446744073709551616.0)
        return static_cast<uint64_t>(numeric);
    return 0;
}

struct PriceRow {
    double input_rate;             // per MTok
    double output_rate;            // per MTok
    double cache_read_multiplier;  // of input_rate
};

struct Usage {
    uint64_t input_tokens = 0;
    uint64_t output_tokens = 0;
    uint64_t cache_read_tokens = 0;
    uint64_t cache_write_tokens = 0;     // cache_creation_input_tokens
    uint64_t cache_write_5m_tokens = 0;  // cache_creation.ephemeral_5m_input_tokens
    uint64_t cache_write_1h_tokens = 0;  // cache_creation.ephemeral_1h_input_tokens
    uint64_t web_search_requests = 0;    // server_tool_use.web_search_requests
};

// Flat charge per server-side web search request (billed $10 / 1,000), added
// on top of token cost.
inline constexpr double WEB_SEARCH_COST_USD = 0.01;
inline constexpr double CACHE_READ_MULTIPLIER = 0.10;
inline constexpr double WRITE_MULTIPLIER_5M = 1.25;
inline constexpr double WRITE_MULTIPLIER_1H = 2.0;
inline constexpr uint64_t HAIKU_5_5_TIER_TOKENS = 100'000;

namespace price_detail {

inline bool is_digit(char c) { return c >= '0' && c <= '9'; }
inline bool is_separator(char c) {  // [\s-]
    return c == '-' || c == ' ' || c == '\t' || c == '\n' || c == '\r' ||
           c == '\f' || c == '\v';
}

inline bool contains(std::string_view id, std::string_view needle) {
    return id.find(needle) != std::string_view::npos;
}

// Regex `$` (no MULTILINE): end of string, or just before a final newline.
inline bool at_end(std::string_view id, size_t pos) {
    return pos == id.size() || (pos + 1 == id.size() && id[pos] == '\n');
}

// `stem[-.]minor`, e.g. ("haiku-5", "5") for `haiku-5[-.]5`.
inline bool contains_versioned(std::string_view id, std::string_view stem,
                               std::string_view minor) {
    for (size_t at = id.find(stem); at != std::string_view::npos;
         at = id.find(stem, at + 1)) {
        size_t next = at + stem.size();
        if (next < id.size() && (id[next] == '-' || id[next] == '.') &&
            id.substr(next + 1, minor.size()) == minor)
            return true;
    }
    return false;
}

// `(fable|mythos)-5[-.]minor`
inline bool is_fable_version(std::string_view id, std::string_view minor) {
    return contains_versioned(id, "fable-5", minor) ||
           contains_versioned(id, "mythos-5", minor);
}

// `sonnet-5(?:-|\[|$)`
inline bool is_sonnet_5(std::string_view id) {
    constexpr std::string_view stem = "sonnet-5";
    for (size_t at = id.find(stem); at != std::string_view::npos;
         at = id.find(stem, at + 1)) {
        size_t next = at + stem.size();
        if (at_end(id, next) || id[next] == '-' || id[next] == '[')
            return true;
    }
    return false;
}

// End position after `-v\d+(?::\d+)?` starting at pos, or npos.
inline size_t bedrock_version_end(std::string_view id, size_t pos) {
    if (id.substr(pos, 2) != "-v") return std::string_view::npos;
    size_t cursor = pos + 2;
    size_t digits_start = cursor;
    while (cursor < id.size() && is_digit(id[cursor])) ++cursor;
    if (cursor == digits_start) return std::string_view::npos;
    if (cursor < id.size() && id[cursor] == ':') {
        size_t after_colon = cursor + 1;
        size_t scan = after_colon;
        while (scan < id.size() && is_digit(id[scan])) ++scan;
        if (scan > after_colon) cursor = scan;
    }
    return cursor;
}

// `(?:-(?:thinking|low|medium|high))?(?:\[|$)`, starting at pos.
inline bool opus_4_end(std::string_view id, size_t pos) {
    for (std::string_view tier : {"-thinking", "-low", "-medium", "-high"}) {
        if (id.substr(pos, tier.size()) == tier) {
            pos += tier.size();
            break;
        }
    }
    return at_end(id, pos) || id[pos] == '[';
}

// The tail after `opus-4`: `(?:[-.]1)?(?:[-@]\d{8})?(?:-v\d+(?::\d+)?)?`
// followed by opus_4_end. Every optional group is
// tried both taken and skipped (regex backtracking); candidates hold the
// positions reachable after each stage.
inline bool opus_4_tail(std::string_view id, size_t pos) {
    std::array<size_t, 8> candidates{};
    size_t count = 0;
    candidates[count++] = pos;
    if (id.substr(pos, 2) == "-1" || id.substr(pos, 2) == ".1")
        candidates[count++] = pos + 2;

    size_t after_dash_one = count;
    for (size_t index = 0; index < after_dash_one; ++index) {
        size_t at = candidates[index];
        if (at < id.size() && (id[at] == '-' || id[at] == '@')) {
            size_t digits = 0;
            while (at + 1 + digits < id.size() && digits < 8 &&
                   is_digit(id[at + 1 + digits]))
                ++digits;
            if (digits == 8) candidates[count++] = at + 9;
        }
    }

    size_t after_date = count;
    for (size_t index = 0; index < after_date; ++index) {
        size_t version_end = bedrock_version_end(id, candidates[index]);
        if (version_end != std::string_view::npos) candidates[count++] = version_end;
    }

    for (size_t index = 0; index < count; ++index) {
        if (opus_4_end(id, candidates[index])) return true;
    }
    return false;
}

// `opus-4(?:[-.]1)?(?:[-@]\d{8})?(?:-v\d+(?::\d+)?)?
// (?:-(?:thinking|low|medium|high))?(?:\[|$)`
inline bool is_opus_4_exact(std::string_view id) {
    constexpr std::string_view stem = "opus-4";
    for (size_t at = id.find(stem); at != std::string_view::npos;
         at = id.find(stem, at + 1)) {
        if (opus_4_tail(id, at + stem.size())) return true;
    }
    return false;
}

// `gemini[\s-]*(?:\d+(?:\.\d+)?[\s-]*)?pro`
inline bool is_gemini_pro(std::string_view id) {
    constexpr std::string_view stem = "gemini";
    for (size_t at = id.find(stem); at != std::string_view::npos;
         at = id.find(stem, at + 1)) {
        size_t cursor = at + stem.size();
        while (cursor < id.size() && is_separator(id[cursor])) ++cursor;
        if (cursor < id.size() && is_digit(id[cursor])) {
            while (cursor < id.size() && is_digit(id[cursor])) ++cursor;
            if (cursor + 1 < id.size() && id[cursor] == '.' &&
                is_digit(id[cursor + 1])) {
                ++cursor;
                while (cursor < id.size() && is_digit(id[cursor])) ++cursor;
            }
            while (cursor < id.size() && is_separator(id[cursor])) ++cursor;
        }
        if (id.substr(cursor, 3) == "pro") return true;
    }
    return false;
}

inline uint64_t saturating_add(uint64_t left, uint64_t right) {
    uint64_t sum = left + right;
    return sum < left ? UINT64_MAX : sum;
}

inline std::string lowercase(std::string_view text) {
    std::string lowered(text);
    for (char &letter : lowered)
        letter = static_cast<char>(std::tolower(static_cast<unsigned char>(letter)));
    return lowered;
}

}  // namespace price_detail

// Input + cache read + cache write; output never counts. The write side is
// cache_creation_input_tokens when non-zero, else the 5m + 1h split.
inline uint64_t prompt_tokens(const Usage &usage) {
    uint64_t write = usage.cache_write_tokens != 0
        ? usage.cache_write_tokens
        : price_detail::saturating_add(usage.cache_write_5m_tokens,
                                       usage.cache_write_1h_tokens);
    return price_detail::saturating_add(
        price_detail::saturating_add(usage.input_tokens, usage.cache_read_tokens),
        write);
}

// First match wins, in the order of SPEC.md "Pricing". `model` may be any
// case; `prompt_token_count` only matters for the Haiku 5.5 tier.
inline PriceRow price_row(std::string_view model, uint64_t prompt_token_count) {
    using namespace price_detail;
    const std::string id = lowercase(model);
    const bool haiku_5_5 = contains_versioned(id, "haiku-5", "5");
    if (haiku_5_5 && prompt_token_count > HAIKU_5_5_TIER_TOKENS)
        return {0.50, 2.50, CACHE_READ_MULTIPLIER};
    if (is_fable_version(id, "2")) return {8.0, 40.0, 0.025};
    if (is_fable_version(id, "1")) return {10.0, 50.0, 0.025};
    if (contains_versioned(id, "opus-5", "5") || contains_versioned(id, "opus-5", "6"))
        return {4.0, 20.0, 0.05};
    if (is_opus_4_exact(id)) return {15.0, 75.0, CACHE_READ_MULTIPLIER};
    if (contains_versioned(id, "sonnet-5", "5") || contains_versioned(id, "sonnet-5", "6"))
        return {2.0, 10.0, 0.05};
    if (is_sonnet_5(id)) return {2.0, 10.0, CACHE_READ_MULTIPLIER};
    if (haiku_5_5) return {0.10, 0.50, CACHE_READ_MULTIPLIER};
    if (contains(id, "haiku-3-5") || contains(id, "3-5-haiku"))
        return {0.8, 4.0, CACHE_READ_MULTIPLIER};
    if (contains(id, "carbon")) return {8.0, 40.0, CACHE_READ_MULTIPLIER};
    if (contains(id, "neon") || contains(id, "orchestrator") || is_gemini_pro(id))
        return {3.0, 15.0, CACHE_READ_MULTIPLIER};
    if (contains(id, "argon")) return {2.0, 10.0, CACHE_READ_MULTIPLIER};
    if (contains(id, "hydrogen") || contains(id, "flash"))
        return {0.50, 2.50, CACHE_READ_MULTIPLIER};
    if (contains(id, "fable") || contains(id, "mythos"))
        return {10.0, 50.0, CACHE_READ_MULTIPLIER};
    if (contains(id, "opus")) return {5.0, 25.0, CACHE_READ_MULTIPLIER};
    if (contains(id, "haiku")) return {1.0, 5.0, CACHE_READ_MULTIPLIER};
    return {3.0, 15.0, CACHE_READ_MULTIPLIER};  // sonnet or unknown
}

inline double cost_for(const Usage &usage, std::string_view model) {
    PriceRow row = price_row(model, prompt_tokens(usage));
    double weighted_writes =
        (usage.cache_write_5m_tokens != 0 || usage.cache_write_1h_tokens != 0)
            ? static_cast<double>(usage.cache_write_5m_tokens) * WRITE_MULTIPLIER_5M +
                  static_cast<double>(usage.cache_write_1h_tokens) * WRITE_MULTIPLIER_1H
            : static_cast<double>(usage.cache_write_tokens) * WRITE_MULTIPLIER_5M;
    double token_cost =
        (static_cast<double>(usage.input_tokens) * row.input_rate +
         static_cast<double>(usage.cache_read_tokens) *
             (row.input_rate * row.cache_read_multiplier) +
         static_cast<double>(usage.output_tokens) * row.output_rate) /
            1'000'000.0 +
        weighted_writes * row.input_rate / 1'000'000.0;
    return token_cost +
           static_cast<double>(usage.web_search_requests) * WEB_SEARCH_COST_USD;
}

// Reads a message.usage object leniently per field (SPEC "Lenient per-field
// parsing"), including the nested cache_creation and server_tool_use objects.
// A nested key that is not an object prices as zero, as in the Python model.
// Returns false when iterating the object fails: simdjson reports a truncated
// or malformed line lazily, and such a line must not count (SPEC "Line-level").
inline bool parse_usage(simdjson::ondemand::object usage_object, Usage &usage) {
    usage = Usage{};
    for (auto field : usage_object) {
        if (field.error() != simdjson::SUCCESS)
            return false;
        std::string_view key;
        if (field.unescaped_key().get(key) != simdjson::SUCCESS) continue;
        if (key == "cache_creation") {
            usage.cache_write_5m_tokens = 0;
            usage.cache_write_1h_tokens = 0;
            simdjson::ondemand::object creation;
            if (field.value().get_object().get(creation) != simdjson::SUCCESS)
                continue;
            for (auto nested : creation) {
                if (nested.error() != simdjson::SUCCESS)
                    return false;
                std::string_view nested_key;
                if (nested.unescaped_key().get(nested_key) != simdjson::SUCCESS)
                    continue;
                if (nested_key == "ephemeral_5m_input_tokens")
                    usage.cache_write_5m_tokens = lenient_count(nested.value());
                else if (nested_key == "ephemeral_1h_input_tokens")
                    usage.cache_write_1h_tokens = lenient_count(nested.value());
            }
        } else if (key == "server_tool_use") {
            usage.web_search_requests = 0;
            simdjson::ondemand::object tool_use;
            if (field.value().get_object().get(tool_use) != simdjson::SUCCESS)
                continue;
            for (auto nested : tool_use) {
                if (nested.error() != simdjson::SUCCESS)
                    return false;
                std::string_view nested_key;
                if (nested.unescaped_key().get(nested_key) != simdjson::SUCCESS)
                    continue;
                if (nested_key == "web_search_requests")
                    usage.web_search_requests = lenient_count(nested.value());
            }
        } else if (key == "input_tokens") {
            usage.input_tokens = lenient_count(field.value());
        } else if (key == "output_tokens") {
            usage.output_tokens = lenient_count(field.value());
        } else if (key == "cache_read_input_tokens") {
            usage.cache_read_tokens = lenient_count(field.value());
        } else if (key == "cache_creation_input_tokens") {
            usage.cache_write_tokens = lenient_count(field.value());
        }
    }
    return true;
}

}  // namespace walker

#endif  // WALKER_PRICING_HPP
