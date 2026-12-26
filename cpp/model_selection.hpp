// SPEC.md "Antigravity model selection": a planner turn that names no model
// takes the latest selection earlier in the same transcript.

#ifndef WALKER_MODEL_SELECTION_HPP
#define WALKER_MODEL_SELECTION_HPP

#include "turn.hpp"

#include <string>
#include <string_view>

#include <simdjson.h>

namespace walker {

// Holds the selection for one transcript file, fed its lines in order.
class ModelSelection {
public:
  // True when `line` selects a model; it is then not a turn.
  bool note(simdjson::ondemand::parser &parser,
            simdjson::padded_string_view line) {
    // Byte prefilter; free of characters a JSON writer may escape.
    if (std::string_view(line.data(), line.size())
            .find("USER_SETTINGS_CHANGE") == std::string_view::npos)
      return false;
    std::string model = read_selection(parser, line);
    if (model.empty())
      return false;
    selected_ = std::move(model);
    return true;
  }

  // Gives a planner turn with no model the selected one. The view stays valid
  // until the next note() that returns true.
  void apply(TurnFields &turn) const {
    if (turn.is_antigravity && turn.model.empty())
      turn.model = selected_;
  }

private:
  // The model id a settings-change line selects: "Gemini 4 Neon (High)" is
  // "gemini-4-neon-high". Other lines give "".
  static std::string read_selection(simdjson::ondemand::parser &parser,
                                    simdjson::padded_string_view line) {
    simdjson::ondemand::document document;
    simdjson::ondemand::object root;
    if (parser.iterate(line).get(document) != simdjson::SUCCESS ||
        document.get_object().get(root) != simdjson::SUCCESS)
      return {};
    std::string_view type;
    std::string_view content;
    for (auto field : root) {
      std::string_view key;
      if (field.error() != simdjson::SUCCESS ||
          field.unescaped_key().get(key) != simdjson::SUCCESS)
        return {};
      std::string_view *member = key == "type"      ? &type
                                 : key == "content" ? &content
                                                    : nullptr;
      if (member && field.value().get_string().get(*member) != simdjson::SUCCESS)
        *member = {};
    }
    if (!document.at_end() || type != "USER_INPUT" ||
        content.find("<USER_SETTINGS_CHANGE>") == std::string_view::npos)
      return {};
    return model_from_notice(content);
  }

  static std::string model_from_notice(std::string_view content) {
    constexpr std::string_view notice =
        "The user changed setting `Model Selection` from ";
    constexpr std::string_view whitespace = " \t\n\r\v\f";
    size_t start = content.find(notice);
    if (start == std::string_view::npos)
      return {};
    size_t separator = content.find(" to ", start + notice.size());
    if (separator == std::string_view::npos)
      return {};
    std::string_view target = content.substr(separator + 4);
    target = target.substr(0, target.find('\n'));
    target = target.substr(0, target.find(". "));
    size_t first = target.find_first_not_of(whitespace);
    if (first == std::string_view::npos)
      return {};
    target = target.substr(first, target.find_last_not_of(whitespace) - first + 1);
    if (target.back() == '.')
      target.remove_suffix(1);
    if (target == "None")
      return {};

    std::string model;
    bool word_break = false;
    for (char character : target) {
      if (character == '(' || character == ')' ||
          whitespace.find(character) != std::string_view::npos) {
        word_break = !model.empty();
        continue;
      }
      if (word_break)
        model.push_back('-');
      word_break = false;
      if (character >= 'A' && character <= 'Z')
        character = static_cast<char>(character - 'A' + 'a');
      model.push_back(character);
    }
    return model;
  }

  std::string selected_;
};

} // namespace walker

#endif // WALKER_MODEL_SELECTION_HPP
