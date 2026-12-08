// One transcript line read into a turn. Shared by cost (cost_walk.hpp),
// events (events.cpp) and pace-hourly so every mode accepts the same lines.
// Handles both the Claude assistant shape and the Antigravity PLANNER_RESPONSE
// shape (SPEC.md "Antigravity lines").

#ifndef WALKER_TURN_HPP
#define WALKER_TURN_HPP

#include "pricing.hpp"

#include <cstdint>
#include <initializer_list>
#include <string>
#include <string_view>

#include <simdjson.h>

namespace walker {

// string_view members point into the parser buffer (or, for an Antigravity
// message_id, into the caller's id_storage) and stay valid until the next
// parse. Empty message_id / timestamp / model mean absent.
struct TurnFields {
  std::string_view message_id;
  std::string_view timestamp;
  std::string_view model;
  Usage usage;
  bool is_assistant = false;
  bool is_antigravity = false;
};

namespace turn_detail {

// Renders a JSON integer or string as its text, like Python's f"{value}" for
// those two types. Floats, booleans, objects and arrays render nothing (the
// SPEC is silent on them, so they count as no id).
inline bool render_step_index(simdjson::ondemand::value value,
                              std::string &text) {
  int64_t signed_value = 0;
  if (value.get_int64().get(signed_value) == simdjson::SUCCESS) {
    text = std::to_string(signed_value);
    return true;
  }
  uint64_t unsigned_value = 0;
  if (value.get_uint64().get(unsigned_value) == simdjson::SUCCESS) {
    text = std::to_string(unsigned_value);
    return true;
  }
  std::string_view string_value;
  if (value.get_string().get(string_value) == simdjson::SUCCESS) {
    text.assign(string_value.data(), string_value.size());
    return true;
  }
  return false;
}

// Claude shape: the `message` object (role, id, model, usage).
struct ClaudeMessage {
  std::string_view message_id;
  std::string_view model;
  Usage usage;
  bool role_assistant = false;
};

// Returns false when iterating the object (or its usage) fails.
inline bool read_message(simdjson::ondemand::object message,
                         ClaudeMessage &out) {
  for (auto field : message) {
    if (field.error() != simdjson::SUCCESS)
      return false;
    std::string_view key;
    if (field.unescaped_key().get(key) != simdjson::SUCCESS)
      continue;
    if (key == "role") {
      std::string_view role;
      if (field.value().get_string().get(role) == simdjson::SUCCESS)
        out.role_assistant = (role == "assistant");
    } else if (key == "id") {
      std::string_view id;
      if (field.value().get_string().get(id) == simdjson::SUCCESS &&
          !id.empty())
        out.message_id = id;
    } else if (key == "model") {
      std::string_view model;
      if (field.value().get_string().get(model) == simdjson::SUCCESS)
        out.model = model;
    } else if (key == "usage") {
      simdjson::ondemand::object usage_object;
      if (field.value().get_object().get(usage_object) != simdjson::SUCCESS)
        continue;
      if (!parse_usage(usage_object, out.usage))
        return false;
    }
  }
  return true;
}

} // namespace turn_detail

// Reads one parsed line. Returns false when the line is not exactly one
// complete JSON object followed only by whitespace (SPEC "Line-level"): a
// truncated line, or one with trailing tokens, is skipped before dedup so it
// never claims its message id. simdjson on-demand reports such damage lazily,
// so every object loop checks each field's error and the document must be at
// its end once the root object is consumed. Otherwise fills `out` and the
// caller checks out.is_assistant. A line whose
// top-level `type` is "PLANNER_RESPONSE" is an Antigravity turn and wins over
// any `message` object on the same line. id_storage holds the synthesized
// "agy-step:<step_index>" text that out.message_id views.
inline bool read_turn(simdjson::ondemand::document &line, TurnFields &out,
                      std::string &id_storage) {
  out = TurnFields{};
  simdjson::ondemand::object root;
  if (line.get_object().get(root) != simdjson::SUCCESS)
    return false;

  std::string_view claude_timestamp;
  turn_detail::ClaudeMessage claude;
  bool message_seen = false;

  bool planner = false;
  std::string_view planner_timestamp;
  std::string_view planner_model;
  Usage planner_usage;
  bool has_step_index = false;
  std::string step_index_text;

  for (auto field : root) {
    if (field.error() != simdjson::SUCCESS)
      return false;
    std::string_view key;
    if (field.unescaped_key().get(key) != simdjson::SUCCESS)
      continue;

    if (key == "timestamp") {
      // Failure leaves the view unchanged; consumers filter the selected timestamp.
      [[maybe_unused]] const auto timestamp_error =
          field.value().get_string().get(claude_timestamp);
    } else if (key == "message") {
      simdjson::ondemand::object message;
      if (field.value().get_object().get(message) != simdjson::SUCCESS)
        continue;
      message_seen = true;
      if (!turn_detail::read_message(message, claude))
        return false;
    } else if (key == "type") {
      std::string_view type;
      if (field.value().get_string().get(type) == simdjson::SUCCESS)
        planner = (type == "PLANNER_RESPONSE");
    } else if (key == "created_at") {
      [[maybe_unused]] const auto timestamp_error =
          field.value().get_string().get(planner_timestamp);
    } else if (key == "step_index") {
      has_step_index = turn_detail::render_step_index(field.value(),
                                                      step_index_text);
    } else if (key == "model") {
      std::string_view model;
      if (field.value().get_string().get(model) == simdjson::SUCCESS)
        planner_model = model;
    } else if (key == "input_tokens") {
      planner_usage.input_tokens = lenient_count(field.value());
    } else if (key == "cache_read_tokens") {
      planner_usage.cache_read_tokens = lenient_count(field.value());
    } else if (key == "cache_creation_tokens") {
      planner_usage.cache_write_tokens = lenient_count(field.value());
    } else if (key == "output_tokens") {
      planner_usage.output_tokens = lenient_count(field.value());
    }
  }
  if (!line.at_end())
    return false;

  if (planner) {
    out.is_antigravity = true;
    out.is_assistant = true;
    out.timestamp = planner_timestamp;
    out.model = planner_model;
    out.usage = planner_usage;
    if (has_step_index) {
      id_storage = "agy-step:" + step_index_text;
      out.message_id = id_storage;
    }
    return true;
  }

  out.is_assistant = message_seen && claude.role_assistant;
  out.timestamp = claude_timestamp;
  out.message_id = claude.message_id;
  out.model = claude.model;
  out.usage = claude.usage;
  return true;
}

// Quota pool a model id belongs to, by case-insensitive substring (ASCII
// folding only, per SPEC). The 3p list is tried before the gemini list.
// Mirrors shared/pricing_model.py pool_for_model.
enum class Pool : std::uint8_t { None, Gemini, ThirdParty };

namespace turn_detail {

inline bool contains_ascii_folded(std::string_view text,
                                  std::string_view lowercase_needle) {
  if (text.size() < lowercase_needle.size())
    return false;
  for (size_t start = 0; start + lowercase_needle.size() <= text.size();
       ++start) {
    size_t offset = 0;
    while (offset < lowercase_needle.size()) {
      unsigned char byte = static_cast<unsigned char>(text[start + offset]);
      if (byte >= 'A' && byte <= 'Z')
        byte = static_cast<unsigned char>(byte - 'A' + 'a');
      if (byte != static_cast<unsigned char>(lowercase_needle[offset]))
        break;
      ++offset;
    }
    if (offset == lowercase_needle.size())
      return true;
  }
  return false;
}

inline bool contains_any(std::string_view text,
                         std::initializer_list<std::string_view> needles) {
  for (std::string_view needle : needles) {
    if (contains_ascii_folded(text, needle))
      return true;
  }
  return false;
}

} // namespace turn_detail

inline Pool pool_for_model(std::string_view model) {
  if (turn_detail::contains_any(model, {"claude", "opus", "sonnet", "haiku",
                                        "fable", "mythos"}))
    return Pool::ThirdParty;
  if (turn_detail::contains_any(model, {"gemini", "orchestrator", "carbon",
                                        "neon", "argon", "hydrogen", "flash"}))
    return Pool::Gemini;
  return Pool::None;
}

} // namespace walker

#endif // WALKER_TURN_HPP
