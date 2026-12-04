// pace-hourly subcommand: hourly USD buckets since --win-start.
// See ../SPEC.md "pace-hourly" for the contract.

#ifndef WALKER_PACE_HOURLY_HPP
#define WALKER_PACE_HOURLY_HPP

#include <string>
#include <vector>

namespace walker::pace_hourly {

int run(const std::vector<std::string> &argv);

} // namespace walker::pace_hourly

#endif // WALKER_PACE_HOURLY_HPP
