// Per-test timing lines for the native unit tests. shared/native_junit.py
// reads them: `test-start: <name>`, then the test's own `FAIL:` / `skip:`
// lines, then `test-time: <name> <seconds>`. A start with no time is a test
// that crashed the binary.
#pragma once

#include <chrono>
#include <cstdio>

namespace walker_test {

template <typename Test> void run_timed(const char *name, Test test) {
  std::fprintf(stderr, "test-start: %s\n", name);
  const auto started = std::chrono::steady_clock::now();
  test();
  const std::chrono::duration<double> elapsed =
      std::chrono::steady_clock::now() - started;
  std::fprintf(stderr, "test-time: %s %.6f\n", name, elapsed.count());
}

} // namespace walker_test

#define RUN_TEST(test) ::walker_test::run_timed(#test, test)
