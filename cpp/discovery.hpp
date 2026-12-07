// Shared transcript discovery. One fused walk used by cost (main.cpp),
// events (events.cpp), beacons-history (beacons.cpp), and search
// (search.cpp). Header-only, like common.hpp.
//
// Why one copy matters: the four per-mode versions drifted twice - the
// shared-error_code truncation bug was fixed in search but not the other
// three, and search grew its own (different) mtime conversion. See
// SPEC.md "Discovery".

#ifndef WALKER_DISCOVERY_HPP
#define WALKER_DISCOVERY_HPP

#include <algorithm>
#include <cstdint>
#include <filesystem>
#include <iostream>
#include <limits>
#include <string>
#include <string_view>
#include <system_error>
#include <type_traits>
#include <unordered_map>
#include <unordered_set>
#include <vector>

#include "archive.hpp"
#include "common.hpp"
#include "walker_roots.hpp"

namespace walker {

namespace fs = std::filesystem;

// Calls on_entry(entry) for each entry of `directory`. Advances with the
// error_code form of increment: an I/O error mid-listing (an SMB root
// dropping) ends that one listing instead of throwing out of the walk. A
// directory that cannot be opened lists nothing. Returns true when the
// listing opened and ran to its end without an error.
template <typename OnEntry>
inline bool for_each_directory_entry(const fs::path &directory,
                                     OnEntry &&on_entry) {
  std::error_code listing_error;
  for (fs::directory_iterator iterator(directory, listing_error), end;
       !listing_error && iterator != end; iterator.increment(listing_error))
    on_entry(*iterator);
  return !listing_error;
}

namespace discovery_detail {

// True when a directory entry named `name` might be the Antigravity
// `.system_generated` directory: an ASCII case-insensitive match, or any
// non-ASCII code unit, since a case-insensitive filesystem may fold such a
// name onto the ASCII one. A false answer means the probe of
// `<directory>/.system_generated/...` cannot find anything through this
// entry.
inline bool may_be_antigravity_marker(const fs::path::string_type &name) {
  constexpr std::string_view marker = ".system_generated";
  bool folded_match = name.size() == marker.size();
  for (size_t index = 0; index < name.size(); ++index) {
    const auto unit =
        static_cast<std::make_unsigned_t<fs::path::value_type>>(name[index]);
    if (unit >= 0x80)
      return true;
    const char letter =
        static_cast<char>(unit >= 'A' && unit <= 'Z' ? unit - 'A' + 'a' : unit);
    if (folded_match && letter != marker[index])
      folded_match = false;
  }
  return folded_match;
}

// What one slug directory's listing said about the Antigravity layout.
struct SlugListing {
  bool listed = false;     // the listing opened and finished without error
  bool saw_marker = false; // an entry may be `.system_generated`
};

// The default on_slug for callers that do not look for Antigravity sessions.
struct IgnoreSlug {
  void operator()(const fs::directory_entry &, const SlugListing &) const {}
};

} // namespace discovery_detail

// on_file(root, slug, session_id, agent_id_or_empty, entry). agent_id is the
// empty string for a parent transcript. on_slug(slug_entry, listing) runs for
// every directory directly under a root, in listing order, after that
// directory's files; a directory skipped by cwd_slug reports listed = false.
template <typename OnFile, typename OnSlug = discovery_detail::IgnoreSlug>
inline void for_each_transcript(const std::vector<ResolvedRoot> &roots,
                                const std::string *cwd_slug, OnFile &&on_file,
                                OnSlug &&on_slug = OnSlug{}) {
  for (const ResolvedRoot &resolved : roots) {
    const fs::path &root = resolved.path;
    // Counted always, reported only for archive-expanded roots: cost mode
    // runs on every status line tick and a stray file in the live tree must
    // not add stderr to every invocation. See SPEC "Discovery".
    uint64_t skipped_suffixes = 0;
    for_each_directory_entry(root, [&](const fs::directory_entry &slug_entry) {
      std::error_code slug_type_error;
      if (!slug_entry.is_directory(slug_type_error))
        return;
      std::string slug = slug_entry.path().filename().string();
      discovery_detail::SlugListing listing;
      if (cwd_slug && slug != *cwd_slug) {
        on_slug(slug_entry, listing);
        return;
      }

      listing.listed = for_each_directory_entry(
          slug_entry.path(), [&](const fs::directory_entry &entry) {
            if (discovery_detail::may_be_antigravity_marker(
                    entry.path().filename().native()))
              listing.saw_marker = true;
            std::error_code type_error;
            if (entry.is_regular_file(type_error)) {
              auto session_id =
                  parent_session_id(entry.path().filename().string());
              if (!session_id) {
                ++skipped_suffixes;
                return;
              }
              on_file(root, slug, *session_id, std::string(), entry);
            } else if (entry.is_directory(type_error)) {
              std::string session_id = entry.path().filename().string();
              // Listing a missing `subagents` path, or one that is not a
              // directory, lists nothing, so no separate stat is needed.
              for_each_directory_entry(
                  entry.path() / "subagents",
                  [&](const fs::directory_entry &agent_entry) {
                    std::error_code agent_type_error;
                    if (!agent_entry.is_regular_file(agent_type_error))
                      return;
                    auto agent_id = subagent_agent_id(
                        agent_entry.path().filename().string());
                    if (!agent_id) {
                      ++skipped_suffixes;
                      return;
                    }
                    on_file(root, slug, session_id, *agent_id, agent_entry);
                  });
            }
          });
      on_slug(slug_entry, listing);
    });
    if (resolved.from_archive && skipped_suffixes > 0) {
      std::cerr << "walker: " << root.string() << ": skipped "
                << skipped_suffixes << " files with an unrecognized suffix\n";
    }
  }
}

// Antigravity layout: a directory directly under a root that holds
// .system_generated/logs/transcript.jsonl is one session. Calls
// on_file(brain_id, entry) with the directory name and the transcript's
// directory entry when `brain` holds one.
template <typename OnFile>
inline void probe_antigravity_transcript(const fs::path &brain,
                                         OnFile &&on_file) {
  std::error_code transcript_error;
  fs::directory_entry transcript(brain / ".system_generated" / "logs" /
                                     "transcript.jsonl",
                                 transcript_error);
  if (!transcript.is_regular_file(transcript_error))
    return;
  on_file(brain.filename().string(), transcript);
}

using GroupMap = std::unordered_map<std::string, std::vector<fs::path>>;

// True when the entry's mtime is readable and earlier than `earliest`.
// Unreadable mtimes err on the side of inclusion.
inline bool entry_mtime_before(const fs::directory_entry &entry,
                               double earliest) {
  std::error_code ec;
  auto mtime = entry.last_write_time(ec);
  if (ec)
    return false;
  return file_mtime_to_unix(mtime) < earliest;
}

namespace discovery_detail {

// One discovered file and its place in the group's walk order.
struct OrderedFile {
  bool is_subagent = false;
  std::string logical_name; // "agent-<id>.jsonl" for a subagent, else empty
  fs::path path;
};

// SPEC walk order inside a group: the parent transcript first, then the
// subagent transcripts in ascending byte order of their logical file name
// (an archived agent-<id>.jsonl.zst orders as agent-<id>.jsonl). The walk
// order decides which copy of a duplicated message id counts, so it must not
// follow directory enumeration order (NTFS lists the <sid>/ directory before
// <sid>.jsonl). Stable, so files with equal keys keep discovery order.
inline std::vector<fs::path> walk_order(std::vector<OrderedFile> &files) {
  std::stable_sort(files.begin(), files.end(),
                   [](const OrderedFile &left, const OrderedFile &right) {
                     if (left.is_subagent != right.is_subagent)
                       return right.is_subagent;
                     return left.logical_name < right.logical_name;
                   });
  std::vector<fs::path> paths;
  paths.reserve(files.size());
  for (OrderedFile &file : files)
    paths.push_back(std::move(file.path));
  return paths;
}

} // namespace discovery_detail

// Group transcripts by group_key(slug, session_id), pruning files whose
// mtime is before `earliest`, each group in SPEC walk order. Pass -infinity
// to disable the prune (skips the mtime fetch entirely - beacons-history
// must see every transcript). include_antigravity adds the ("antigravity",
// <directory>) groups; only the modes that count Antigravity turns (cost,
// events, pace-hourly) ask for them. The Antigravity probe runs only for a
// directory whose own listing showed a possible `.system_generated` entry or
// did not finish, so a root of Claude slugs costs no failed stats; the probes
// still run after every Claude transcript is claimed, in root and listing
// order.
namespace discovery_detail {

template <typename ProbeAntigravity>
inline GroupMap discover_groups_with_probe(
    const std::vector<ResolvedRoot> &roots, double earliest,
    bool include_antigravity, ProbeAntigravity &&probe_antigravity) {
  std::unordered_map<std::string, std::vector<OrderedFile>> ordered_groups;
  std::unordered_set<std::string> claimed;
  const bool prune = earliest > -std::numeric_limits<double>::infinity();
  std::vector<fs::path> antigravity_candidates;
  for_each_transcript(
      roots, nullptr,
      [&](const fs::path &, const std::string &slug,
          const std::string &session_id, const std::string &agent_id,
          const fs::directory_entry &entry) {
        if (prune && entry_mtime_before(entry, earliest))
          return;
        std::string key = slug;
        key.push_back('\0');
        key.append(session_id);
        key.push_back('\0');
        key.append(agent_id);
        if (!claimed.insert(std::move(key)).second)
          return;
        OrderedFile file;
        file.path = entry.path();
        if (!agent_id.empty()) {
          file.is_subagent = true;
          file.logical_name = "agent-" + agent_id + ".jsonl";
        }
        ordered_groups[group_key(slug, session_id)].push_back(std::move(file));
      },
      [&](const fs::directory_entry &slug_entry, const SlugListing &listing) {
        if (include_antigravity && (!listing.listed || listing.saw_marker))
          antigravity_candidates.push_back(slug_entry.path());
      });
  for (const fs::path &brain : antigravity_candidates) {
    probe_antigravity(brain, [&](const std::string &brain_id,
                                 const fs::directory_entry &entry) {
      if (prune && entry_mtime_before(entry, earliest))
        return;
      std::string key = "antigravity";
      key.push_back('\0');
      key.append(brain_id);
      key.push_back('\0');
      if (!claimed.insert(std::move(key)).second)
        return;
      OrderedFile file;
      file.path = entry.path();
      ordered_groups[group_key("antigravity", brain_id)].push_back(
          std::move(file));
    });
  }
  GroupMap groups;
  groups.reserve(ordered_groups.size());
  for (auto &[key, files] : ordered_groups)
    groups.emplace(key, walk_order(files));
  return groups;
}

} // namespace discovery_detail

inline GroupMap discover_groups(const std::vector<ResolvedRoot> &roots,
                                double earliest,
                                bool include_antigravity = false) {
  return discovery_detail::discover_groups_with_probe(
      roots, earliest, include_antigravity,
      [](const fs::path &brain, auto &&on_file) {
        probe_antigravity_transcript(brain, on_file);
      });
}

} // namespace walker

#endif // WALKER_DISCOVERY_HPP
