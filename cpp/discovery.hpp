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
#include <system_error>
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
// directory that cannot be opened lists nothing.
template <typename OnEntry>
inline void for_each_directory_entry(const fs::path &directory,
                                     OnEntry &&on_entry) {
  std::error_code listing_error;
  for (fs::directory_iterator iterator(directory, listing_error), end;
       !listing_error && iterator != end; iterator.increment(listing_error))
    on_entry(*iterator);
}

// on_file(root, slug, session_id, agent_id_or_empty, entry). agent_id is the
// empty string for a parent transcript.
template <typename OnFile>
inline void for_each_transcript(const std::vector<ResolvedRoot> &roots,
                                const std::string *cwd_slug, OnFile &&on_file) {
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
      if (cwd_slug && slug != *cwd_slug)
        return;

      for_each_directory_entry(
          slug_entry.path(), [&](const fs::directory_entry &entry) {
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
              fs::path subagents_directory = entry.path() / "subagents";
              std::error_code subagents_error;
              if (!fs::is_directory(subagents_directory, subagents_error))
                return;
              for_each_directory_entry(
                  subagents_directory,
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
    });
    if (resolved.from_archive && skipped_suffixes > 0) {
      std::cerr << "walker: " << root.string() << ": skipped "
                << skipped_suffixes << " files with an unrecognized suffix\n";
    }
  }
}

// Antigravity layout: a directory directly under a root that holds
// .system_generated/logs/transcript.jsonl is one session. on_file(brain_id,
// entry) gets the directory name and the transcript's directory entry.
template <typename OnFile>
inline void for_each_antigravity_transcript(
    const std::vector<ResolvedRoot> &roots, OnFile &&on_file) {
  for (const ResolvedRoot &resolved : roots) {
    for_each_directory_entry(
        resolved.path, [&](const fs::directory_entry &brain) {
          std::error_code type_error;
          if (!brain.is_directory(type_error))
            return;
          std::error_code transcript_error;
          fs::directory_entry transcript(brain.path() / ".system_generated" /
                                             "logs" / "transcript.jsonl",
                                         transcript_error);
          if (!transcript.is_regular_file(transcript_error))
            return;
          on_file(brain.path().filename().string(), transcript);
        });
  }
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
// events, pace-hourly) ask for them.
inline GroupMap discover_groups(const std::vector<ResolvedRoot> &roots,
                                double earliest,
                                bool include_antigravity = false) {
  std::unordered_map<std::string, std::vector<discovery_detail::OrderedFile>>
      ordered_groups;
  std::unordered_set<std::string> claimed;
  const bool prune = earliest > -std::numeric_limits<double>::infinity();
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
        discovery_detail::OrderedFile file;
        file.path = entry.path();
        if (!agent_id.empty()) {
          file.is_subagent = true;
          file.logical_name = "agent-" + agent_id + ".jsonl";
        }
        ordered_groups[group_key(slug, session_id)].push_back(std::move(file));
      });
  if (include_antigravity) {
    for_each_antigravity_transcript(
        roots, [&](const std::string &brain_id,
                   const fs::directory_entry &entry) {
          if (prune && entry_mtime_before(entry, earliest))
            return;
          std::string key = "antigravity";
          key.push_back('\0');
          key.append(brain_id);
          key.push_back('\0');
          if (!claimed.insert(std::move(key)).second)
            return;
          discovery_detail::OrderedFile file;
          file.path = entry.path();
          ordered_groups[group_key("antigravity", brain_id)].push_back(
              std::move(file));
        });
  }
  GroupMap groups;
  groups.reserve(ordered_groups.size());
  for (auto &[key, files] : ordered_groups)
    groups.emplace(key, discovery_detail::walk_order(files));
  return groups;
}

} // namespace walker

#endif // WALKER_DISCOVERY_HPP
