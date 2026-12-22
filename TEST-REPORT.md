agent-walker test report — 2026-12-22T08:12:48+00:00
============================================================

Status:       BASELINE (Phase 4 baseline-gated — CI rejects regression vs ci.yml thresholds)
Conformance:  PASS (2063 checks across measured impls)
Cumulative:   99.90% line/statement coverage (14967/14980 pooled across 4 impls)
Git:          3e4d49c (pr-crew/direct-issue-38170-2c0b9cbd)
Target:       100% line/statement coverage in all four implementations

Per-implementation coverage
------------------------------------------------------------
impl   metric         covered/total    cover   conformance
rust   lines              3533/3542   99.75%   PASS (516 ok)
cpp    lines              4714/4714  100.00%   PASS (516 ok)
go     statements         2441/2445   99.84%   PASS (516 ok)
zig    lines              4279/4279   100.00%   PASS (515 ok)

### rust — 99.75% (9 lines uncovered)
    archive.rs                66/66    100.00%
    beacons.rs               518/522    99.23%   <-- 4 uncovered
    content.rs               151/151   100.00%
    events.rs                158/158   100.00%
    main.rs                  215/215   100.00%
    mod.rs                     2/3      66.67%   <-- 1 uncovered
    pace_hourly.rs           171/171   100.00%
    pace_hourly_tests.rs     256/256   100.00%
    pricing.rs                94/94    100.00%
    pricing_tests.rs         198/198   100.00%
    search.rs               1314/1318   99.70%   <-- 4 uncovered
    transcript.rs            166/166   100.00%
    turn.rs                  142/142   100.00%
    usage.rs                  74/74    100.00%
    walker_roots.rs            8/8     100.00%

### cpp — 100.00% (0 lines uncovered)
    archive.hpp              145/145   100.00%
    beacons.cpp             1062/1062  100.00%
    common.hpp               120/120   100.00%
    cost_walk.hpp             75/75    100.00%
    discovery.hpp            173/173   100.00%
    events.cpp               280/280   100.00%
    json_writer.hpp           46/46    100.00%
    main.cpp                 203/203   100.00%
    pace_hourly.cpp          255/255   100.00%
    pricing.hpp              229/229   100.00%
    search.cpp              1746/1746  100.00%
    turn.hpp                 165/165   100.00%
    walker_roots.hpp         215/215   100.00%

### go — 99.84% (4 statements uncovered)
    archive.go                40/40    100.00%
    beacons.go               493/495    99.60%   <-- 2 uncovered
    discovery.go              89/89    100.00%
    events.go                118/118   100.00%
    main.go                  181/181   100.00%
    pace_hourly.go           155/155   100.00%
    pricing.go                92/92    100.00%
    search.go                968/970    99.79%   <-- 2 uncovered
    transcript_lines.go       31/31    100.00%
    turn_scanner.go          142/142   100.00%
    walker_roots.go          125/125   100.00%
    workers.go                 7/7     100.00%

### zig — 100.00% (0 lines uncovered)
    archive.zig               45/45    100.00%
    beacons.zig              770/770   100.00%
    events.zig               186/186   100.00%
    main.zig                 693/693   100.00%
    pace_hourly.zig          276/276   100.00%
    pricing.zig              209/209   100.00%
    search.zig              1686/1686  100.00%
    turn.zig                 224/224   100.00%
    walker_roots.zig         190/190   100.00%

Regenerate: `python shared/coverage.py`  (see CLAUDE.md)
