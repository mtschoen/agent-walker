// `^`/`$` semantics for `--regex` (SPEC.md "Regex semantics") on every standard
// library the walker builds with.
//
// Libraries that have std::regex::multiline use it directly. The Visual Studio
// 2022 STL does not: its `^` and `$` always match around '\n' and never around
// '\r'. LineAnchorDialect restores the requested behavior there without
// touching the matcher:
//   - `^` is decided by the character the matcher reads when it steps one
//     position back, so LineAnchorIterator changes what a step back reads.
//   - `$` reads the current character, which literals read too, so it is
//     rewritten to an equivalent lookahead instead.
#pragma once

#include <cstddef>
#include <iterator>
#include <regex>
#include <string>
#include <string_view>

namespace walker::search {

// Forward reads see the subject unchanged. A read straight after operator--
// (the matcher's look behind) sees a substitute: in multiline mode '\r' reads
// as '\n', so `^` matches after it; otherwise '\n' reads as a control byte
// that, like '\n', is not a word character, so `^` fails and `\b` is
// unaffected.
class LineAnchorIterator {
public:
  using iterator_category = std::bidirectional_iterator_tag;
  using value_type = char;
  using difference_type = std::ptrdiff_t;
  using pointer = const char *;
  using reference = const char &;

  LineAnchorIterator() = default;
  LineAnchorIterator(const char *position, bool multiline)
      : position_(position), multiline_(multiline) {}

  const char *base() const { return position_; }

  reference operator*() const {
    static constexpr char kLineFeed = '\n';
    static constexpr char kNotALineBreak = '\x01';
    if (stepped_back_) {
      if (multiline_ && *position_ == '\r')
        return kLineFeed;
      if (!multiline_ && *position_ == '\n')
        return kNotALineBreak;
    }
    return *position_;
  }
  LineAnchorIterator &operator++() {
    ++position_;
    stepped_back_ = false;
    return *this;
  }
  LineAnchorIterator operator++(int) {
    auto previous = *this;
    ++*this;
    return previous;
  }
  LineAnchorIterator &operator--() {
    --position_;
    stepped_back_ = true;
    return *this;
  }
  LineAnchorIterator operator--(int) {
    auto previous = *this;
    --*this;
    return previous;
  }
  bool operator==(const LineAnchorIterator &other) const {
    return position_ == other.position_;
  }

private:
  const char *position_ = nullptr;
  bool multiline_ = false;
  bool stepped_back_ = false;
};

// Rewrite the anchors of an ECMAScript pattern for a matcher whose own anchors
// cannot be configured. Escapes and bracket expressions are copied unchanged,
// and a malformed pattern stays malformed.
inline std::string rewriteLineAnchors(std::string_view pattern,
                                      bool multiline) {
  std::string rewritten;
  rewritten.reserve(pattern.size());
  bool in_brackets = false;
  for (size_t index = 0; index < pattern.size(); ++index) {
    char current = pattern[index];
    if (current == '\\') {
      rewritten += current;
      if (index + 1 < pattern.size())
        rewritten += pattern[++index];
    } else if (in_brackets) {
      rewritten += current;
      char next = index + 1 < pattern.size() ? pattern[index + 1] : '\0';
      if (current == '[' && (next == ':' || next == '.' || next == '=')) {
        // [:name:], [.name.], [=name=]: their ']' does not close the class.
        const char terminator[] = {next, ']', '\0'};
        size_t end = pattern.find(terminator, index + 2);
        if (end != std::string_view::npos) {
          rewritten += pattern.substr(index + 1, end + 1 - index);
          index = end + 1;
        }
      } else if (current == ']') {
        in_brackets = false;
      }
    } else if (current == '$') {
      // End of subject; in multiline mode also before a line break.
      rewritten += multiline ? "(?![^\\r\\n])" : "(?![\\s\\S])";
    } else if (current == '^' && multiline) {
      // Wrapped so the matcher's start-of-match skip, which only knows '\n',
      // does not pass over a position that follows '\r'.
      rewritten += "(?=^)";
    } else {
      rewritten += current;
      in_brackets = current == '[';
    }
  }
  return rewritten;
}

template <class Regex>
concept HasMultilineFlag = requires { Regex::multiline; };

// Each specialization supplies compile() and the matching iterator. Only the
// one the toolchain selects is instantiated.
template <class Regex, bool = HasMultilineFlag<Regex>>
struct LineAnchorDialect {
  using Iterator = const char *;

  static Regex compile(std::string_view pattern,
                       typename Regex::flag_type flags, bool multiline) {
    if (multiline)
      flags |= Regex::multiline;
    return Regex(pattern.begin(), pattern.end(), flags);
  }
  static Iterator iterator(const char *position, bool) { return position; }
  static const char *position(Iterator iterator) { return iterator; }
};

template <class Regex> struct LineAnchorDialect<Regex, false> {
  using Iterator = LineAnchorIterator;

  static Regex compile(std::string_view pattern,
                       typename Regex::flag_type flags, bool multiline) {
    return Regex(rewriteLineAnchors(pattern, multiline), flags);
  }
  static Iterator iterator(const char *position, bool multiline) {
    return Iterator(position, multiline);
  }
  static const char *position(const Iterator &iterator) {
    return iterator.base();
  }
};

} // namespace walker::search
