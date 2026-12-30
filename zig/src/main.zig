// Native pace-walker -- Zig implementation (cross-platform: Linux + Windows + macOS).
// See ../SPEC.md for the contract every implementation must honor.
//
// Linux uses raw syscalls via std.os.linux (no libc). Darwin uses libc (std.c)
// since it has no stable syscall ABI. Windows uses Win32 directly.
//
// Over 500 lines because the three platform discovery walks, the cost walk and
// the shared JSON helpers grew here together; splitting is a separate task.

const std = @import("std");
const builtin = @import("builtin");
const Allocator = std.mem.Allocator;
const beacons = @import("beacons.zig");
const search = @import("search.zig");
const events = @import("events.zig");
const pace_hourly = @import("pace_hourly.zig");
const pricing = @import("pricing.zig");
const model_selection = @import("model_selection.zig");
const turn_reader = @import("turn.zig");
const walker_roots = @import("walker_roots.zig");
const archive = @import("archive.zig");

pub const VERSION = "zig/0.3.0";
pub const is_windows = builtin.os.tag == .windows;
pub const is_darwin = builtin.os.tag == .macos;

pub const ResolvedRoot = struct {
    path: []const u8,
    from_archive: bool = false,
};

// ─── Platform abstraction ────────────────────────────────────────────────────

const PlatformFd = if (is_windows) *anyopaque else i32;

pub const platform = if (is_windows) struct {
    pub const HANDLE = *anyopaque;
    const DWORD = u32;
    const BOOL = i32;
    const WCHAR = u16;
    pub const LARGE_INTEGER = extern union { parts: extern struct { lo: u32, hi: i32 }, quad: i64 };
    pub const INVALID_HANDLE_VALUE: HANDLE = @ptrFromInt(@as(usize, @bitCast(@as(isize, -1))));
    pub const FILETIME = extern struct {
        lo: u32 = 0,
        hi: u32 = 0,
        pub fn toUnix(ft: FILETIME) f64 {
            const hns: i64 = (@as(i64, ft.hi) << 32) | @as(i64, ft.lo);
            return @as(f64, @floatFromInt(hns - 116_444_736_000_000_000)) / 10_000_000.0;
        }
    };
    pub const WIN32_FILE_ATTRIBUTE_DATA = extern struct {
        dwFileAttributes: u32,
        ftCreationTime: FILETIME,
        ftLastAccessTime: FILETIME,
        ftLastWriteTime: FILETIME,
        nFileSizeHigh: u32,
        nFileSizeLow: u32,
    };
    pub const WIN32_FIND_DATAW = extern struct {
        dwFileAttributes: u32,
        ftCreationTime: FILETIME,
        ftLastAccessTime: FILETIME,
        ftLastWriteTime: FILETIME,
        nFileSizeHigh: u32,
        nFileSizeLow: u32,
        dwReserved0: u32,
        dwReserved1: u32,
        cFileName: [260]u16,
        cAlternateFileName: [14]u16,
    };
    const SECURITY_ATTRIBUTES = extern struct {
        nLength: u32,
        lpSecurityDescriptor: ?*anyopaque,
        bInheritHandle: i32,
    };
    pub const GENERIC_READ = 0x80000000;
    pub const FILE_SHARE_READ = 0x00000001;
    pub const OPEN_EXISTING = 3;
    pub const FILE_ATTRIBUTE_NORMAL = 0x80;
    pub const FILE_ATTRIBUTE_DIRECTORY = 0x10;
    pub const STD_OUTPUT_HANDLE: u32 = @bitCast(@as(i32, -11));

    extern "kernel32" fn GetSystemTimeAsFileTime(*FILETIME) callconv(.winapi) void;
    extern "kernel32" fn QueryPerformanceCounter(*LARGE_INTEGER) callconv(.winapi) BOOL;
    extern "kernel32" fn QueryPerformanceFrequency(*LARGE_INTEGER) callconv(.winapi) BOOL;
    pub extern "kernel32" fn GetFullPathNameW(lpFileName: [*:0]const u16, nBufferLength: u32, lpBuffer: ?[*]u16, lpFilePart: ?*?[*:0]u16) callconv(.winapi) u32;
    pub extern "kernel32" fn GetFileAttributesExW([*:0]const u16, u32, *WIN32_FILE_ATTRIBUTE_DATA) callconv(.winapi) BOOL;
    pub extern "kernel32" fn GetLastError() callconv(.winapi) u32;
    extern "kernel32" fn GetCommandLineW() callconv(.winapi) [*:0]const u16;
    extern "kernel32" fn GetEnvironmentVariableW([*:0]const u16, [*]u16, u32) callconv(.winapi) u32;
    extern "kernel32" fn GetStdHandle(nStdHandle: u32) callconv(.winapi) ?HANDLE;
    extern "kernel32" fn WriteFile(hFile: HANDLE, lpBuffer: *const anyopaque, nNumberOfBytesToWrite: u32, lpNumberOfBytesWritten: *u32, lpOverlapped: ?*anyopaque) callconv(.winapi) BOOL;
    extern "kernel32" fn ReadFile(hFile: HANDLE, lpBuffer: *anyopaque, nNumberOfBytesToRead: u32, lpNumberOfBytesRead: *u32, lpOverlapped: ?*anyopaque) callconv(.winapi) BOOL;
    extern "kernel32" fn CreateFileW(lpFileName: [*:0]const u16, dwDesiredAccess: u32, dwShareMode: u32, lpSecurityAttributes: ?*const SECURITY_ATTRIBUTES, dwCreationDisposition: u32, dwFlagsAndAttributes: u32, hTemplateFile: ?HANDLE) callconv(.winapi) ?HANDLE;
    extern "kernel32" fn CloseHandle(hObject: HANDLE) callconv(.winapi) BOOL;
    pub extern "kernel32" fn FindFirstFileW(lpFileName: [*:0]const u16, lpFindFileData: *WIN32_FIND_DATAW) callconv(.winapi) ?HANDLE;
    pub extern "kernel32" fn FindNextFileW(hFindFile: HANDLE, lpFindFileData: *WIN32_FIND_DATAW) callconv(.winapi) BOOL;
    pub extern "kernel32" fn FindClose(hFindFile: HANDLE) callconv(.winapi) BOOL;
} else struct {
    pub const linux = std.os.linux;
};

pub fn nowUnix() f64 {
    if (is_windows) {
        var ft: platform.FILETIME = .{};
        platform.GetSystemTimeAsFileTime(&ft);
        return ft.toUnix();
    } else if (is_darwin) {
        var ts: std.c.timespec = undefined;
        _ = std.c.clock_gettime(std.c.CLOCK.REALTIME, &ts);
        return @as(f64, @floatFromInt(ts.sec)) + @as(f64, @floatFromInt(ts.nsec)) / 1_000_000_000.0;
    } else {
        var ts: platform.linux.timespec = undefined;
        _ = platform.linux.clock_gettime(platform.linux.CLOCK.REALTIME, &ts);
        return @as(f64, @floatFromInt(ts.sec)) + @as(f64, @floatFromInt(ts.nsec)) / 1_000_000_000.0;
    }
}

pub fn perfNow() i64 {
    if (is_windows) {
        var v: platform.LARGE_INTEGER = undefined;
        _ = platform.QueryPerformanceCounter(&v);
        return v.quad;
    } else if (is_darwin) {
        var ts: std.c.timespec = undefined;
        _ = std.c.clock_gettime(std.c.CLOCK.MONOTONIC, &ts);
        return ts.sec * 1_000_000_000 + ts.nsec;
    } else {
        var ts: platform.linux.timespec = undefined;
        _ = platform.linux.clock_gettime(platform.linux.CLOCK.MONOTONIC, &ts);
        return ts.sec * 1_000_000_000 + ts.nsec;
    }
}

pub fn perfFreq() i64 {
    if (is_windows) {
        var v: platform.LARGE_INTEGER = undefined;
        _ = platform.QueryPerformanceFrequency(&v);
        return v.quad;
    } else {
        return 1_000_000_000;
    }
}

pub fn writeStdout(bytes: []const u8) void {
    if (is_windows) {
        const h = platform.GetStdHandle(platform.STD_OUTPUT_HANDLE).?;
        var written: u32 = 0;
        var offset: usize = 0;
        while (offset < bytes.len) {
            const chunk: u32 = @intCast(@min(bytes.len - offset, 65536));
            const ptr: *const anyopaque = @ptrCast(bytes.ptr + offset);
            _ = platform.WriteFile(h, ptr, chunk, &written, null);
            if (written == 0) break;
            offset += written;
        }
    } else if (is_darwin) {
        var offset: usize = 0;
        while (offset < bytes.len) {
            const n = std.c.write(1, bytes.ptr + offset, bytes.len - offset);
            if (n <= 0) break;
            offset += @intCast(n);
        }
    } else {
        var offset: usize = 0;
        while (offset < bytes.len) {
            const n = platform.linux.write(1, bytes.ptr + offset, bytes.len - offset);
            const signed: isize = @bitCast(n);
            if (signed <= 0) break;
            offset += @intCast(signed);
        }
    }
}

pub fn writeStderr(bytes: []const u8) void {
    if (is_windows) {
        const h = platform.GetStdHandle(@bitCast(@as(i32, -12))).?;
        var written: u32 = 0;
        var offset: usize = 0;
        while (offset < bytes.len) {
            const chunk: u32 = @intCast(@min(bytes.len - offset, 65536));
            const ptr: *const anyopaque = @ptrCast(bytes.ptr + offset);
            _ = platform.WriteFile(h, ptr, chunk, &written, null);
            if (written == 0) break;
            offset += written;
        }
    } else if (is_darwin) {
        var offset: usize = 0;
        while (offset < bytes.len) {
            const n = std.c.write(2, bytes.ptr + offset, bytes.len - offset);
            if (n <= 0) break;
            offset += @intCast(n);
        }
    } else {
        var offset: usize = 0;
        while (offset < bytes.len) {
            const n = platform.linux.write(2, bytes.ptr + offset, bytes.len - offset);
            const signed: isize = @bitCast(n);
            if (signed <= 0) break;
            offset += @intCast(signed);
        }
    }
}

/// The Win32 wide form of `path`, made absolute and verbatim (`\\?\C:\...`,
/// or `\\?\UNC\server\share\...`) so Win32 calls are not capped at MAX_PATH:
/// without the longPathAware manifest every call on a path of 260 or more
/// characters fails, and discovery then kept such a file unpruned (mtimeOk
/// fails open) yet could not read it, or never listed a long slug directory.
/// GetFullPathNameW resolves relative paths, `/`, `.` and `..` first, since a
/// verbatim path skips that step. The same conversion Rust's std applies.
pub fn widePath(alloc: Allocator, path: []const u8) ![:0]u16 {
    const wide = try std.unicode.utf8ToUtf16LeAllocZ(alloc, path);
    defer alloc.free(wide);
    const needed = platform.GetFullPathNameW(wide.ptr, 0, null, null);
    if (needed == 0) return error.BadPath;
    const full = try alloc.alloc(u16, needed);
    defer alloc.free(full);
    const written = platform.GetFullPathNameW(wide.ptr, needed, full.ptr, null);
    if (written == 0 or written >= needed) return error.BadPath;
    const resolved = full[0..written];
    const verbatim = std.unicode.utf8ToUtf16LeStringLiteral("\\\\?\\");
    const device = std.unicode.utf8ToUtf16LeStringLiteral("\\\\.\\");
    if (std.mem.startsWith(u16, resolved, verbatim) or std.mem.startsWith(u16, resolved, device)) {
        return alloc.dupeSentinel(u16, resolved, 0);
    }
    const unc = std.unicode.utf8ToUtf16LeStringLiteral("\\\\");
    if (std.mem.startsWith(u16, resolved, unc)) {
        return std.mem.concatWithSentinel(alloc, u16, &.{ std.unicode.utf8ToUtf16LeStringLiteral("\\\\?\\UNC\\"), resolved[2..] }, 0);
    }
    return std.mem.concatWithSentinel(alloc, u16, &.{ verbatim, resolved }, 0);
}

// ─── File I/O abstraction ────────────────────────────────────────────────────

fn fileOpen(alloc: Allocator, path: []const u8) !PlatformFd {
    if (is_windows) {
        const wide_path = try widePath(alloc, path);
        const h = platform.CreateFileW(wide_path.ptr, platform.GENERIC_READ, platform.FILE_SHARE_READ, null, platform.OPEN_EXISTING, platform.FILE_ATTRIBUTE_NORMAL, null) orelse return error.OpenFailed;
        if (h == platform.INVALID_HANDLE_VALUE) return error.OpenFailed;
        return h;
    } else if (is_darwin) {
        const zpath = try alloc.dupeSentinel(u8, path, 0);
        defer alloc.free(zpath);
        const fd = std.c.openat(std.c.AT.FDCWD, zpath, .{});
        if (fd < 0) return error.OpenFailed;
        return fd;
    } else {
        const zpath = try alloc.dupeSentinel(u8, path, 0);
        defer alloc.free(zpath);
        const ret = platform.linux.openat(platform.linux.AT.FDCWD, zpath, .{}, 0);
        const fd: i32 = @bitCast(@as(u32, @truncate(ret)));
        if (fd < 0) return error.OpenFailed;
        return fd;
    }
}

fn fileClose(fd: PlatformFd) void {
    if (is_windows) {
        _ = platform.CloseHandle(fd);
    } else if (is_darwin) {
        _ = std.c.close(fd);
    } else {
        _ = platform.linux.close(fd);
    }
}

fn fileRead(fd: PlatformFd, buf: []u8) !usize {
    if (is_windows) {
        var n: u32 = 0;
        if (platform.ReadFile(fd, buf.ptr, @intCast(buf.len), &n, null) == 0) return error.ReadFailed;
        return n;
    } else if (is_darwin) {
        const n = std.c.read(fd, buf.ptr, buf.len);
        if (n < 0) return error.ReadFailed;
        return @intCast(n);
    } else {
        const n = platform.linux.read(fd, buf.ptr, buf.len);
        const signed: isize = @bitCast(n);
        if (signed < 0) return error.ReadFailed;
        return @intCast(signed);
    }
}

pub fn readEntireFileRaw(alloc: Allocator, path: []const u8) ![]u8 {
    const fd = try fileOpen(alloc, path);
    defer fileClose(fd);
    var buf: std.ArrayList(u8) = .empty;
    var read_buf: [65536]u8 = undefined;
    while (true) {
        const n = fileRead(fd, &read_buf) catch break;
        if (n == 0) break;
        buf.appendSlice(alloc, read_buf[0..n]) catch break;
    }
    return buf.toOwnedSlice(alloc) catch buf.items;
}

pub fn readEntireFile(alloc: Allocator, path: []const u8) ![]u8 {
    const raw = try readEntireFileRaw(alloc, path);
    if (!archive.isCompressedTranscript(path)) return raw;
    defer alloc.free(raw);
    return archive.inflate(alloc, raw) orelse {
        const message = try std.fmt.allocPrint(
            alloc,
            "walker: unreadable archive file, skipping: {s}\n",
            .{path},
        );
        writeStderr(message);
        return error.DecodeFailed;
    };
}

const FirstLineReader = struct {
    context: *anyopaque,
    readFn: *const fn (*anyopaque, []u8) anyerror!usize,

    fn read(self: FirstLineReader, buffer: []u8) !usize {
        return self.readFn(self.context, buffer);
    }
};

const PlatformFileReader = struct {
    file: PlatformFd,

    fn read(context: *anyopaque, buffer: []u8) !usize {
        const self: *PlatformFileReader = @ptrCast(@alignCast(context));
        return fileRead(self.file, buffer);
    }
};

fn readFirstLineFromReader(alloc: Allocator, reader: FirstLineReader) ![]u8 {
    var line: std.ArrayList(u8) = .empty;
    var read_buffer: [4096]u8 = undefined;
    while (true) {
        const count = try reader.read(&read_buffer);
        if (count == 0) break;
        const chunk = read_buffer[0..count];
        if (std.mem.indexOfScalar(u8, chunk, '\n')) |newline| {
            try line.appendSlice(alloc, chunk[0..newline]);
            break;
        }
        try line.appendSlice(alloc, chunk);
    }
    return line.toOwnedSlice(alloc);
}

pub fn readFirstLine(alloc: Allocator, path: []const u8) ![]u8 {
    var platform_reader: PlatformFileReader = .{ .file = try fileOpen(alloc, path) };
    defer fileClose(platform_reader.file);
    return readFirstLineFromReader(alloc, .{
        .context = &platform_reader,
        .readFn = PlatformFileReader.read,
    });
}

const CountingFirstLineReader = struct {
    position: usize = 0,
    bytes_read: usize = 0,

    fn read(context: *anyopaque, buffer: []u8) !usize {
        const self: *CountingFirstLineReader = @ptrCast(@alignCast(context));
        for (buffer, 0..) |*byte, index| {
            const position = self.position + index;
            byte.* = if (position == 8192) '\n' else if (position < 8192) 'x' else 'b';
        }
        self.position += buffer.len;
        self.bytes_read += buffer.len;
        return buffer.len;
    }
};

test "core: first-line reader stops near metadata newline" {
    var source: CountingFirstLineReader = .{};
    const line = try readFirstLineFromReader(std.testing.allocator, .{
        .context = &source,
        .readFn = CountingFirstLineReader.read,
    });
    defer std.testing.allocator.free(line);
    try std.testing.expectEqual(@as(usize, 8192), line.len);
    try std.testing.expectEqual(@as(usize, 12288), source.bytes_read);
}

// Tests in imported files only run when something references the file.
test "core: discover imported tests" {
    _ = beacons;
    _ = pricing;
    _ = turn_reader;
    _ = model_selection;
    _ = pace_hourly;
    _ = events;
    _ = search;
    _ = walker_roots;
}

test "core: a group walks its parent first, then the rest in byte order of logical file name" {
    var paths = [_][]const u8{
        "root/slug/sid/subagents/agent-b.jsonl",
        "root/slug/sid/subagents/agent-a.jsonl",
        "root/slug/sid/subagents/agent-a-b.jsonl.zst",
        "archive/host/slug/sid.jsonl.zst",
        "root/slug/sid/subagents/agent-B.jsonl",
    };
    sortGroupPaths("sid", &paths);
    const expected = [_][]const u8{
        "archive/host/slug/sid.jsonl.zst",
        "root/slug/sid/subagents/agent-B.jsonl",
        "root/slug/sid/subagents/agent-a-b.jsonl.zst",
        "root/slug/sid/subagents/agent-a.jsonl",
        "root/slug/sid/subagents/agent-b.jsonl",
    };
    for (expected, paths) |want, got| try std.testing.expectEqualStrings(want, got);
}

test "core: the first subagent file by name claims a shared message id" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    // Discovery listed the two files in reverse name order; each claims "shared".
    var paths = [_][]const u8{ "slug/sid/subagents/agent-b.jsonl", "slug/sid/subagents/agent-a.jsonl" };
    const line_for_a = "{\"timestamp\":\"2026-05-10T11:30:00Z\",\"message\":{\"role\":\"assistant\",\"id\":\"shared\",\"model\":\"claude-sonnet-4-5\",\"usage\":{\"input_tokens\":1000000}}}";
    const line_for_b = "{\"timestamp\":\"2026-05-10T11:30:00Z\",\"message\":{\"role\":\"assistant\",\"id\":\"shared\",\"model\":\"claude-sonnet-4-5\",\"usage\":{\"input_tokens\":5000000}}}";
    sortGroupPaths("sid", &paths);
    var seen = std.StringHashMap(void).init(alloc);
    var trailing: f64 = 0.0;
    var window: f64 = 0.0;
    var turns: model_selection.TurnReader = .{};
    for (paths) |path| {
        const line = if (std.mem.endsWith(u8, path, "agent-a.jsonl")) line_for_a else line_for_b;
        processLine(alloc, line, &turns, &seen, 0.0, 0.0, 0.0, &trailing, &window);
    }
    try std.testing.expectApproxEqAbs(@as(f64, 3.0), trailing, 1e-9);
}

test "core: a cost line with trailing content is skipped and does not claim its id" {
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    const line = "{\"timestamp\":\"2026-05-10T11:30:00Z\",\"message\":{\"role\":\"assistant\",\"id\":\"m\",\"model\":\"claude-sonnet-4-5\",\"usage\":{\"input_tokens\":1000000}}}";
    var seen = std.StringHashMap(void).init(alloc);
    var trailing: f64 = 0.0;
    var window: f64 = 0.0;
    var turns: model_selection.TurnReader = .{};
    processLine(alloc, line ++ " xyz", &turns, &seen, 0.0, 0.0, 0.0, &trailing, &window);
    processLine(alloc, line ++ "}", &turns, &seen, 0.0, 0.0, 0.0, &trailing, &window);
    processLine(alloc, line ++ "{\"x\":1}", &turns, &seen, 0.0, 0.0, 0.0, &trailing, &window);
    try std.testing.expectEqual(@as(f64, 0.0), trailing);
    processLine(alloc, line, &turns, &seen, 0.0, 0.0, 0.0, &trailing, &window);
    try std.testing.expectApproxEqAbs(@as(f64, 3.0), trailing, 1e-9);
}

test "core: releasing a file buffer keeps small capacity and drops a large one" {
    var file_arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer file_arena.deinit();
    _ = try file_arena.allocator().alloc(u8, 1024);
    releaseFileBuffer(&file_arena);
    const small_capacity = file_arena.queryCapacity();
    try std.testing.expect(small_capacity >= 1024 and small_capacity <= retained_file_buffer_bytes);
    _ = try file_arena.allocator().alloc(u8, retained_file_buffer_bytes * 2);
    releaseFileBuffer(&file_arena);
    try std.testing.expect(file_arena.queryCapacity() <= retained_file_buffer_bytes);
}

test "os_specific:windows: widePath makes Win32 paths absolute and verbatim" {
    if (!is_windows) return error.SkipZigTest;
    var arena = std.heap.ArenaAllocator.init(std.testing.allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    const cases = [_]struct { input: []const u8, expected: []const u8 }{
        .{ .input = "C:/projects/../slug/a.jsonl", .expected = "\\\\?\\C:\\slug\\a.jsonl" },
        .{ .input = "\\\\server\\share\\a.jsonl", .expected = "\\\\?\\UNC\\server\\share\\a.jsonl" },
        .{ .input = "\\\\?\\C:\\already", .expected = "\\\\?\\C:\\already" },
        .{ .input = "C:\\slug\\*", .expected = "\\\\?\\C:\\slug\\*" },
    };
    for (cases) |case| {
        const wide = try widePath(alloc, case.input);
        try std.testing.expectEqualStrings(case.expected, try std.unicode.utf16LeToUtf8Alloc(alloc, wide));
    }
    const relative = try std.unicode.utf16LeToUtf8Alloc(alloc, try widePath(alloc, "slug/a.jsonl"));
    try std.testing.expect(std.mem.startsWith(u8, relative, "\\\\?\\"));
    try std.testing.expect(std.mem.endsWith(u8, relative, "\\slug\\a.jsonl"));
    const long_name: [300]u8 = @splat('x');
    const long_wide = try std.unicode.utf16LeToUtf8Alloc(alloc, try widePath(alloc, "C:/" ++ long_name));
    try std.testing.expectEqualStrings("\\\\?\\C:\\" ++ long_name, long_wide);
}

test "os_specific:windows: the Windows mtime prune keeps a listed file written at or after earliest" {
    if (!is_windows) return error.SkipZigTest;
    var entry = std.mem.zeroes(platform.WIN32_FIND_DATAW);
    // 2026-01-01T00:00:00Z as a FILETIME: 100 ns ticks since 1601-01-01.
    const ticks: u64 = (1_767_225_600 * 10_000_000) + 116_444_736_000_000_000;
    entry.ftLastWriteTime = .{ .lo = @truncate(ticks), .hi = @truncate(ticks >> 32) };
    try std.testing.expect(findDataMtimeOk(entry, 1_767_225_600.0));
    try std.testing.expect(findDataMtimeOk(entry, 1_767_225_599.0));
    try std.testing.expect(!findDataMtimeOk(entry, 1_767_225_601.0));
}

// ─── mtime filter ────────────────────────────────────────────────────────────

fn mtimeOk(alloc: Allocator, path: []const u8, earliest: f64) bool {
    if (is_windows) {
        const wide_path = widePath(alloc, path) catch return true;
        var info: platform.WIN32_FILE_ATTRIBUTE_DATA = undefined;
        if (platform.GetFileAttributesExW(wide_path.ptr, 0, &info) == 0) return true;
        return info.ftLastWriteTime.toUnix() >= earliest;
    } else if (is_darwin) {
        const zpath = alloc.dupeSentinel(u8, path, 0) catch return true;
        defer alloc.free(zpath);
        var st: std.c.Stat = undefined;
        if (std.c.fstatat(std.c.AT.FDCWD, zpath, &st, 0) != 0) return true;
        const mt = st.mtime();
        const mtime = @as(f64, @floatFromInt(mt.sec)) +
            @as(f64, @floatFromInt(mt.nsec)) / 1_000_000_000.0;
        return mtime >= earliest;
    } else {
        const zpath = alloc.dupeSentinel(u8, path, 0) catch return true;
        defer alloc.free(zpath);
        var statx_buf: platform.linux.Statx = std.mem.zeroes(platform.linux.Statx);
        const ret = platform.linux.statx(
            platform.linux.AT.FDCWD,
            zpath,
            0,
            .{ .MTIME = true },
            &statx_buf,
        );
        const signed: isize = @bitCast(ret);
        if (signed < 0) return true;
        const mtime = @as(f64, @floatFromInt(statx_buf.mtime.sec)) +
            @as(f64, @floatFromInt(statx_buf.mtime.nsec)) / 1_000_000_000.0;
        return mtime >= earliest;
    }
}

// ─── Command-line parsing ────────────────────────────────────────────────────

pub fn getArgs(alloc: Allocator) ![][]const u8 {
    if (is_windows) {
        return getArgsWindows(alloc);
    } else if (is_darwin) {
        return getArgsDarwin(alloc);
    } else {
        return getArgsLinux(alloc);
    }
}

// On Darwin libc exposes argv via _NSGetArgv()/_NSGetArgc() (crt_externs.h).
extern "c" fn _NSGetArgv() *[*][*:0]u8;
extern "c" fn _NSGetArgc() *c_int;

fn getArgsDarwin(alloc: Allocator) ![][]const u8 {
    const argc: usize = @intCast(_NSGetArgc().*);
    const argv = _NSGetArgv().*;
    var out: std.ArrayList([]const u8) = .empty;
    var i: usize = 1; // skip argv[0]
    while (i < argc) : (i += 1) {
        const arg = std.mem.span(argv[i]);
        try out.append(alloc, try alloc.dupe(u8, arg));
    }
    return out.toOwnedSlice(alloc);
}

fn getArgsLinux(alloc: Allocator) ![][]const u8 {
    const fd: i32 = @bitCast(@as(u32, @truncate(platform.linux.openat(
        platform.linux.AT.FDCWD,
        "/proc/self/cmdline\x00",
        .{},
        0,
    ))));
    if (fd < 0) return error.OpenFailed;
    defer _ = platform.linux.close(fd);

    var buf: [65536]u8 = undefined;
    var total: usize = 0;
    while (total < buf.len) {
        const n = platform.linux.read(fd, buf[total..].ptr, buf.len - total);
        const signed: isize = @bitCast(n);
        if (signed <= 0) break;
        total += @intCast(signed);
    }

    var out: std.ArrayList([]const u8) = .empty;
    var i: usize = 0;
    var first = true;
    while (i < total) {
        var end = i;
        while (end < total and buf[end] != 0) end += 1;
        if (!first)
            try out.append(alloc, try alloc.dupe(u8, buf[i..end]));
        first = false;
        i = end + 1;
    }
    return out.toOwnedSlice(alloc);
}

fn getArgsWindows(alloc: Allocator) ![][]const u8 {
    const wcmd = platform.GetCommandLineW();
    const wlen = std.mem.len(wcmd);
    const ws = wcmd[0..wlen];

    var out: std.ArrayList([]const u8) = .empty;
    var i: usize = 0;
    var first = true;

    while (i < wlen) {
        while (i < wlen and (ws[i] == ' ' or ws[i] == '\t')) i += 1;
        if (i >= wlen) break;

        var tok: std.ArrayList(u16) = .empty;
        var in_q = false;
        var quoted = false;
        while (i < wlen) {
            const c = ws[i];
            if (c == '"') {
                in_q = !in_q;
                quoted = true;
                i += 1;
            } else if (!in_q and (c == ' ' or c == '\t')) break else {
                try tok.append(alloc, c);
                i += 1;
            }
        }

        if ((tok.items.len > 0 or quoted) and !first)
            try out.append(alloc, try std.unicode.utf16LeToUtf8Alloc(alloc, tok.items));
        first = false;
        tok.deinit(alloc);
    }
    return out.toOwnedSlice(alloc);
}

pub fn getEnvVar(alloc: Allocator, name: []const u8) ?[]const u8 {
    if (is_windows) {
        var wn: [256:0]u16 = undefined;
        const n = std.unicode.utf8ToUtf16Le(wn[0..255], name) catch return null;
        wn[n] = 0;
        var wv: [32768]u16 = undefined;
        const len = platform.GetEnvironmentVariableW(@ptrCast(&wn), &wv, @intCast(wv.len));
        if (len == 0) return null;
        return std.unicode.utf16LeToUtf8Alloc(alloc, wv[0..len]) catch null;
    } else if (is_darwin) {
        const name_z = alloc.dupeSentinel(u8, name, 0) catch return null;
        defer alloc.free(name_z);
        const v = std.c.getenv(name_z) orelse return null;
        return alloc.dupe(u8, std.mem.span(v)) catch null;
    } else {
        // Read /proc/self/environ to find the variable without libc
        const fd: i32 = @bitCast(@as(u32, @truncate(platform.linux.openat(
            platform.linux.AT.FDCWD,
            "/proc/self/environ\x00",
            .{},
            0,
        ))));
        if (fd < 0) return null;
        defer _ = platform.linux.close(fd);

        var buf: [65536]u8 = undefined;
        var total: usize = 0;
        while (total < buf.len) {
            const rd = platform.linux.read(fd, buf[total..].ptr, buf.len - total);
            const signed: isize = @bitCast(rd);
            if (signed <= 0) break;
            total += @intCast(signed);
        }

        // Entries are null-separated: NAME=VALUE\0NAME=VALUE\0...
        var i: usize = 0;
        while (i < total) {
            var end = i;
            while (end < total and buf[end] != 0) end += 1;
            const entry = buf[i..end];
            if (entry.len > name.len and entry[name.len] == '=' and
                std.mem.eql(u8, entry[0..name.len], name))
            {
                return alloc.dupe(u8, entry[name.len + 1 ..]) catch null;
            }
            i = end + 1;
        }
        return null;
    }
}

// ─── CLI ─────────────────────────────────────────────────────────────────────

const Cli = struct {
    period: u64 = 0,
    win_start: f64 = 0.0,
    now: ?f64 = null,
    root: ?[]const u8 = null,
    extra_roots: [][]const u8 = &.{},
    archive_roots: [][]const u8 = &.{},
    read_config: bool = true,
};

fn parseCli(alloc: Allocator, argv: [][]const u8) !Cli {
    var cli = Cli{};
    var extras: std.ArrayList([]const u8) = .empty;
    var archive_roots: std.ArrayList([]const u8) = .empty;
    var win_start_set = false;
    var i: usize = 0;
    while (i < argv.len) {
        const flag = argv[i];
        i += 1;
        if (std.mem.eql(u8, flag, "--period")) {
            cli.period = std.fmt.parseInt(u64, grab(argv, &i, "--period"), 10) catch die("--period: invalid");
        } else if (std.mem.eql(u8, flag, "--win-start")) {
            cli.win_start = std.fmt.parseFloat(f64, grab(argv, &i, "--win-start")) catch die("--win-start: invalid");
            win_start_set = true;
        } else if (std.mem.eql(u8, flag, "--now")) {
            cli.now = std.fmt.parseFloat(f64, grab(argv, &i, "--now")) catch die("--now: invalid");
        } else if (std.mem.eql(u8, flag, "--projects-root")) {
            cli.root = grab(argv, &i, "--projects-root");
        } else if (std.mem.eql(u8, flag, "--extra-projects-root")) {
            try extras.append(alloc, grab(argv, &i, "--extra-projects-root"));
        } else if (std.mem.eql(u8, flag, "--archive-root")) {
            try archive_roots.append(alloc, grab(argv, &i, "--archive-root"));
        } else if (std.mem.eql(u8, flag, "--no-config")) {
            cli.read_config = false;
        } else if (std.mem.eql(u8, flag, "--version")) {
            writeStdout(VERSION ++ "\n");
            std.process.exit(0);
        } else {
            std.debug.print("walker: unknown flag: {s}\n", .{flag});
            usagePointer();
            std.process.exit(2);
        }
    }
    if (cli.period == 0) die("--period is required");
    if (!win_start_set) die("--win-start is required");
    cli.extra_roots = try extras.toOwnedSlice(alloc);
    cli.archive_roots = try archive_roots.toOwnedSlice(alloc);
    return cli;
}

pub fn grab(argv: [][]const u8, i: *usize, flag: []const u8) []const u8 {
    if (i.* >= argv.len) {
        std.debug.print("walker: {s} needs a value\n", .{flag});
        usagePointer();
        std.process.exit(2);
    }
    defer i.* += 1;
    return argv[i.*];
}

pub fn usagePointer() void {
    std.debug.print("Run 'agent-walker --help' for usage.\n", .{});
}

pub fn die(msg: []const u8) noreturn {
    std.debug.print("walker: {s}\n", .{msg});
    usagePointer();
    std.process.exit(2);
}

const HELP =
    \\agent-walker - fast cost & progress walker over Claude Code transcripts
    \\
    \\USAGE:
    \\    agent-walker [SUBCOMMAND] [OPTIONS]
    \\
    \\With no subcommand it runs `cost` (back-compat for the status line).
    \\
    \\SUBCOMMANDS:
    \\    cost              Trailing + window USD over the transcript fleet (default)
    \\    search <pattern>  Cross-root/-machine content search over transcripts
    \\    events            One NDJSON line per assistant turn (ts, usd, model, session)
    \\    pace-hourly       Hourly USD buckets since --win-start (weekly pace needle)
    \\    beacons-latest    Most recent <progress-beacon> for a session
    \\    beacons-history   Calibration bias_factor over begin/end beacon pairs
    \\
    \\COST OPTIONS (default mode):
    \\    --period <seconds>            Required. Trailing-window length.
    \\    --win-start <unix>            Required. Cost-window start (unix epoch).
    \\    --projects-root <path>        Transcript root (default: ~/.claude/projects).
    \\    --extra-projects-root <path>  Additional root; repeatable.
    \\    --archive-root <path>         Compressed archive root; repeatable.
    \\    --no-config                   Skip ~/.claude/walker-roots.json extras.
    \\    --now <unix>                  Pin "now" (default: wall clock; for tests).
    \\
    \\PACE-HOURLY OPTIONS:
    \\    --win-start <unix>            Required. Window start; bucket 0 begins here.
    \\    --pool <gemini|3p>            Count only Antigravity turns in that quota pool.
    \\    (plus the root flags and --now above; no --period)
    \\
    \\GLOBAL:
    \\    -h, --help     Show this help.
    \\    --version      Print <lang>/<version>.
    \\
    \\Full contract: SPEC.md in the source tree.
    \\
;

fn isHelpFlag(s: []const u8) bool {
    return std.mem.eql(u8, s, "-h") or std.mem.eql(u8, s, "--help");
}

// Help is shown when: no args, or the first arg is -h/--help, or the first
// arg is a known subcommand followed by -h/--help. See SPEC.md "Help & usage".
fn wantsHelp(argv: [][]const u8) bool {
    if (argv.len == 0) return true;
    if (isHelpFlag(argv[0])) return true;
    const subs = [_][]const u8{ "cost", "beacons-latest", "beacons-history", "search", "events", "pace-hourly" };
    for (subs) |s| {
        if (std.mem.eql(u8, argv[0], s)) {
            return argv.len > 1 and isHelpFlag(argv[1]);
        }
    }
    return false;
}

// ─── ISO 8601 ────────────────────────────────────────────────────────────────

pub fn parseTs(s: []const u8) !f64 {
    // Accept ISO 8601: "YYYY-MM-DDTHH:MM:SS[.frac][Z|+HH:MM|-HH:MM]".
    // Rust/C++/Go all accept the numeric-offset form; Zig must too.
    if (s.len < 19) return error.Bad;
    if (s[4] != '-' or s[7] != '-' or s[10] != 'T' or s[13] != ':' or s[16] != ':')
        return error.Bad;
    const yr: i32 = try std.fmt.parseInt(i32, s[0..4], 10);
    const mo: u32 = try std.fmt.parseInt(u32, s[5..7], 10);
    const dy: u32 = try std.fmt.parseInt(u32, s[8..10], 10);
    const hr: u32 = try std.fmt.parseInt(u32, s[11..13], 10);
    const mn: u32 = try std.fmt.parseInt(u32, s[14..16], 10);
    const sc: u32 = try std.fmt.parseInt(u32, s[17..19], 10);
    // Per SPEC: malformed ISO 8601 → skip. Range-validate so values like
    // "2026-13-99T99:99:99Z" don't silently roll into a real epoch second.
    if (mo < 1 or mo > 12) return error.Bad;
    const dim_max: u32 = @intCast(dim(mo, yr));
    if (dy < 1 or dy > dim_max) return error.Bad;
    if (hr > 23 or mn > 59 or sc > 60) return error.Bad;
    // Fractional seconds (optional).
    var frac: f64 = 0.0;
    var pos: usize = 19;
    if (pos < s.len and s[pos] == '.') {
        pos += 1;
        const start = pos;
        while (pos < s.len and s[pos] >= '0' and s[pos] <= '9') : (pos += 1) {}
        if (pos == start) return error.Bad;
        const fs = s[start..pos];
        const fn_ = try std.fmt.parseInt(u64, fs, 10);
        frac = @as(f64, @floatFromInt(fn_)) / std.math.pow(f64, 10.0, @as(f64, @floatFromInt(fs.len)));
    }
    // Timezone: optional Z, +HH:MM, -HH:MM, or absent (naive UTC).
    var tz_offset_sec: i64 = 0;
    if (pos < s.len) {
        const c = s[pos];
        if (c == 'Z') {
            pos += 1;
        } else if (c == '+' or c == '-') {
            // Need +HH:MM (5 more chars).
            if (pos + 6 > s.len) return error.Bad;
            if (s[pos + 3] != ':') return error.Bad;
            const tz_h: i64 = try std.fmt.parseInt(i64, s[pos + 1 .. pos + 3], 10);
            const tz_m: i64 = try std.fmt.parseInt(i64, s[pos + 4 .. pos + 6], 10);
            if (tz_h > 23 or tz_m > 59) return error.Bad;
            const sign: i64 = if (c == '-') -1 else 1;
            tz_offset_sec = sign * (tz_h * 3600 + tz_m * 60);
            pos += 6;
        } else {
            return error.Bad;
        }
    }
    if (pos != s.len) return error.Bad;
    const epoch_sec: i64 = calToUnix(yr, mo, dy, hr, mn, sc) - tz_offset_sec;
    return @as(f64, @floatFromInt(epoch_sec)) + frac;
}

fn leap(y: i32) bool {
    return (@rem(y, 4) == 0 and @rem(y, 100) != 0) or @rem(y, 400) == 0;
}
fn dim(m: u32, y: i32) i64 {
    return switch (m) {
        1, 3, 5, 7, 8, 10, 12 => 31,
        4, 6, 9, 11 => 30,
        2 => if (leap(y)) 29 else 28,
        else => 0,
    };
}
fn calToUnix(yr: i32, mo: u32, dy: u32, hr: u32, mn: u32, sc: u32) i64 {
    var d: i64 = 0;
    var y: i32 = 1970;
    if (yr >= 1970) {
        while (y < yr) : (y += 1) d += if (leap(y)) 366 else 365;
    } else {
        while (y > yr) : (y -= 1) d -= if (leap(y - 1)) 366 else 365;
    }
    var m: u32 = 1;
    while (m < mo) : (m += 1) d += dim(m, yr);
    d += @as(i64, dy) - 1;
    return d * 86400 + @as(i64, hr) * 3600 + @as(i64, mn) * 60 + @as(i64, sc);
}

// ─── JSON Scanner helpers ────────────────────────────────────────────────────
//
// Five-field token streaming over the JSONL hot path. Beats
// `std.json.parseFromSlice(Value, ...)` by ~10x because it skips the
// `ObjectMap` allocation and per-string dup that `Value` materialization
// requires. Strings returned with `.alloc_if_needed` are slices into the
// input buffer (zero-copy) when no escape decoding is required, which is
// the typical case for the keys we read (`role`, `id`, `model`,
// `timestamp`, `input_tokens`, etc.).

/// Peek-and-descend into an object. Returns true if the next value was an
/// object (and consumes its `object_begin`); false otherwise (and skips
/// the value entirely). Caller iterates keys until parseObjectKey returns
/// null (i.e. `object_end`).
pub fn enterObject(scanner: *std.json.Scanner) !bool {
    const peek = try scanner.peekNextTokenType();
    if (peek != .object_begin) {
        try scanner.skipValue();
        return false;
    }
    _ = try scanner.next();
    return true;
}

/// Read the next object key, or return null when we've hit `object_end`.
/// Returned slice is valid as long as the input buffer (and arena) is.
pub fn parseObjectKey(scanner: *std.json.Scanner, alloc: Allocator) !?[]const u8 {
    const tok = try scanner.nextAlloc(alloc, .alloc_if_needed);
    return switch (tok) {
        .object_end => null,
        .string => |s| s,
        .allocated_string => |s| s,
        else => error.UnexpectedToken,
    };
}

/// Read a string-typed value, or skip+null when the value is something
/// else (null, number, etc.). Callers use this for "give me the string
/// if it's a string, otherwise treat as missing."
pub fn parseStringValue(scanner: *std.json.Scanner, alloc: Allocator) !?[]const u8 {
    const peek = try scanner.peekNextTokenType();
    if (peek != .string) {
        try scanner.skipValue();
        return null;
    }
    const tok = try scanner.nextAlloc(alloc, .alloc_if_needed);
    return switch (tok) {
        .string, .allocated_string => |s| s,
        else => null,
    };
}

/// Read a non-negative integer value. Numbers come back as their raw
/// byte slice from Scanner; we try integer parse, then float fallback,
/// to match the behavior of the prior `ju64(obj, key)` helper.
pub fn parseU64Value(scanner: *std.json.Scanner, alloc: Allocator) !u64 {
    const peek = try scanner.peekNextTokenType();
    if (peek != .number) {
        try scanner.skipValue();
        return 0;
    }
    const tok = try scanner.nextAlloc(alloc, .alloc_if_needed);
    const slice: []const u8 = switch (tok) {
        .number, .allocated_number => |s| s,
        else => return 0,
    };
    if (std.fmt.parseInt(u64, slice, 10)) |n| {
        return n;
    } else |_| {}
    // A scanner `.number` token is always a valid JSON number, which
    // parseFloat accepts; the same-line catch keeps the impossible-failure
    // arm off its own source line. Out-of-range numbers are treated as
    // absent per SPEC "Lenient per-field parsing"; an unguarded
    // @intFromFloat on f >= 2^64 is safety-checked illegal behavior
    // (observed panic on 1e300).
    const f = std.fmt.parseFloat(f64, slice) catch return 0;
    return if (f >= 0.0 and f < 18446744073709551616.0) @intFromFloat(f) else 0;
}

// ─── Group walking ───────────────────────────────────────────────────────────

const Pair = struct { trailing: f64, window: f64 };

/// Bytes of file-buffer capacity a worker keeps between files. Transcripts
/// up to this size reuse the same pages; a larger one is returned to the
/// system as soon as its lines are consumed.
pub const retained_file_buffer_bytes: usize = 4 * 1024 * 1024;

/// Ends one file's buffer lifetime. File buffers live in their own arena so
/// they do not pile up in the group arena (whose last allocation is rarely
/// the buffer, so freeing it there reclaims nothing) until the group ends.
pub fn releaseFileBuffer(file_arena: *std.heap.ArenaAllocator) void {
    _ = file_arena.reset(.{ .retain_with_limit = retained_file_buffer_bytes });
}

fn walkGroup(alloc: Allocator, file_arena: *std.heap.ArenaAllocator, paths: []const []const u8, pc: f64, ws: f64) Pair {
    const earliest = @min(pc, ws);
    var trailing: f64 = 0.0;
    var window: f64 = 0.0;
    var seen = std.StringHashMap(void).init(alloc);
    defer {
        var it = seen.keyIterator();
        while (it.next()) |k| alloc.free(k.*);
        seen.deinit();
    }

    for (paths) |path| {
        defer releaseFileBuffer(file_arena);
        const data = readEntireFile(file_arena.allocator(), path) catch continue;

        var turns: model_selection.TurnReader = .{};
        var iter = std.mem.splitScalar(u8, data, '\n');
        while (iter.next()) |line| {
            processLine(alloc, line, &turns, &seen, earliest, pc, ws, &trailing, &window);
        }
    }
    return .{ .trailing = trailing, .window = window };
}

fn processLine(
    alloc: Allocator,
    raw: []const u8,
    turns: *model_selection.TurnReader,
    seen: *std.StringHashMap(void),
    earliest: f64,
    pc: f64,
    ws: f64,
    trailing: *f64,
    window: *f64,
) void {
    const line = std.mem.trim(u8, raw, " \t\r\n");
    if (line.len == 0) return;

    const turn = turns.read(alloc, line) orelse return;
    if (!turn.is_assistant) return;

    if (turn.message_id.len > 0) {
        if (seen.contains(turn.message_id)) return;
        // alloc is a worker arena: on a put failure the duped key is
        // reclaimed at arena deinit, so no manual free is needed.
        const key = alloc.dupe(u8, turn.message_id) catch return;
        seen.put(key, {}) catch return;
    }

    const timestamp_seconds = parseTs(turn.timestamp) catch return;
    if (timestamp_seconds < earliest) return;

    const cost = pricing.costFor(turn.usage, turn.model);
    if (timestamp_seconds >= pc) trailing.* += cost;
    if (timestamp_seconds >= ws) window.* += cost;
}

// ─── Directory discovery ─────────────────────────────────────────────────────

pub const FileMap = std.StringHashMap(std.ArrayList([]const u8));
pub const PATH_SEP = if (is_windows) '\\' else '/';

fn addFile(alloc: Allocator, map: *FileMap, slug: []const u8, sid: []const u8, path: []const u8) !void {
    const key = try std.fmt.allocPrint(alloc, "{s}\x00{s}", .{ slug, sid });
    const gop = try map.getOrPut(key);
    if (!gop.found_existing) {
        gop.value_ptr.* = .empty;
    } else alloc.free(key);
    try gop.value_ptr.*.append(alloc, path);
}

/// Resolve the user's home directory. On Windows, USERPROFILE is canonical
/// (HOME is often unset, or a git-bash POSIX path like /c/Users/...), so
/// prefer it and fall back to HOME; elsewhere prefer HOME, fall back to
/// USERPROFILE. Caller frees the returned slice.
pub fn homeDir(alloc: Allocator) ?[]const u8 {
    const primary = if (is_windows) "USERPROFILE" else "HOME";
    const secondary = if (is_windows) "HOME" else "USERPROFILE";
    if (getEnvVar(alloc, primary)) |home| return home;
    return getEnvVar(alloc, secondary);
}

pub fn defaultRoot(alloc: Allocator) ![]const u8 {
    if (homeDir(alloc)) |home| {
        defer alloc.free(home);
        return std.fmt.allocPrint(alloc, "{s}{c}.claude{c}projects", .{ home, PATH_SEP, PATH_SEP });
    }
    return alloc.dupe(u8, ".claude/projects");
}

pub fn isDirectory(path: []const u8) bool {
    var arena = std.heap.ArenaAllocator.init(std.heap.page_allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    if (is_windows) {
        const wide_path = widePath(alloc, path) catch return false;
        defer alloc.free(wide_path);
        var info: platform.WIN32_FILE_ATTRIBUTE_DATA = undefined;
        if (platform.GetFileAttributesExW(wide_path.ptr, 0, &info) == 0) return false;
        return (info.dwFileAttributes & platform.FILE_ATTRIBUTE_DIRECTORY) != 0;
    } else if (is_darwin) {
        const zpath = alloc.dupeSentinel(u8, path, 0) catch return false;
        defer alloc.free(zpath);
        var st: std.c.Stat = undefined;
        if (std.c.fstatat(std.c.AT.FDCWD, zpath, &st, 0) != 0) return false;
        return (st.mode & 0o170000) == 0o040000;
    } else {
        const linux = platform.linux;
        const zpath = alloc.dupeSentinel(u8, path, 0) catch return false;
        defer alloc.free(zpath);
        var statx_buf: linux.Statx = std.mem.zeroes(linux.Statx);
        const ret = linux.statx(linux.AT.FDCWD, zpath, 0, .{}, &statx_buf);
        const signed: isize = @bitCast(ret);
        if (signed < 0) return false;
        return (statx_buf.mode & 0o170000) == 0o040000;
    }
}

pub fn listSubdirectories(alloc: Allocator, path: []const u8) ![][]const u8 {
    var list: std.ArrayList([]const u8) = .empty;
    if (is_windows) {
        const pat = try std.fmt.allocPrint(alloc, "{s}\\*", .{path});
        defer alloc.free(pat);
        const entries = try findFilesWin(alloc, pat);
        for (entries.items) |e| {
            if (e.dwFileAttributes & platform.FILE_ATTRIBUTE_DIRECTORY == 0) continue;
            const name_w = std.mem.span(@as([*:0]const u16, @ptrCast(&e.cFileName)));
            if (name_w.len == 0) continue;
            if (name_w.len == 1 and name_w[0] == '.') continue;
            if (name_w.len == 2 and name_w[0] == '.' and name_w[1] == '.') continue;
            const name = try std.unicode.utf16LeToUtf8Alloc(alloc, name_w);
            defer alloc.free(name);
            const sub = try std.fmt.allocPrint(alloc, "{s}\\{s}", .{ path, name });
            try list.append(alloc, sub);
        }
    } else if (is_darwin) {
        const path_z = try alloc.dupeSentinel(u8, path, 0);
        defer alloc.free(path_z);
        const dir = std.c.opendir(path_z) orelse return error.OpenFailed;
        defer _ = std.c.closedir(dir);
        while (std.c.readdir(dir)) |ent| {
            if (ent.type != std.c.DT.DIR) continue;
            const name_ptr: [*:0]const u8 = @ptrCast(&ent.name);
            const name = std.mem.span(name_ptr);
            if (name.len == 0) continue;
            if (name[0] == '.' and (name.len == 1 or (name.len == 2 and name[1] == '.'))) continue;
            const sub = try std.fmt.allocPrint(alloc, "{s}/{s}", .{ path, name });
            try list.append(alloc, sub);
        }
    } else {
        const linux = platform.linux;
        const path_z = try alloc.dupeSentinel(u8, path, 0);
        defer alloc.free(path_z);
        const fd_ret = linux.openat(linux.AT.FDCWD, path_z, .{ .DIRECTORY = true }, 0);
        const fd: i32 = @bitCast(@as(u32, @truncate(fd_ret)));
        if (fd < 0) return error.OpenFailed;
        defer _ = linux.close(fd);
        var dent_buf: [8192]u8 = undefined;
        while (true) {
            const n = linux.getdents64(fd, &dent_buf, dent_buf.len);
            const signed: isize = @bitCast(n);
            if (signed <= 0) break;
            var offset: usize = 0;
            while (offset < n) {
                const entry = @as(*align(1) const linux.dirent64, @ptrCast(&dent_buf[offset]));
                offset += entry.reclen;
                if (entry.type != linux.DT.DIR) continue;
                const name_ptr: [*:0]const u8 = @ptrCast(&entry.name);
                const name = std.mem.span(name_ptr);
                if (name.len == 0) continue;
                if (name[0] == '.' and (name.len == 1 or (name.len == 2 and name[1] == '.'))) continue;
                const sub = try std.fmt.allocPrint(alloc, "{s}/{s}", .{ path, name });
                try list.append(alloc, sub);
            }
        }
    }
    return list.toOwnedSlice(alloc);
}

/// Multi-root discovery: walk every resolved root and merge entries into
/// one (slug,sid) -> [paths] map. Groups from different roots that share a
/// (slug,sid) are merged (seen_ids dedup at walk_group time handles
/// duplicate entries).
pub fn discover(alloc: Allocator, roots: []const ResolvedRoot, earliest: f64) !FileMap {
    return discoverGroups(alloc, roots, earliest, false);
}

/// `discover`, plus the Antigravity layout when `include_antigravity` is set:
/// only the modes that count Antigravity turns (cost, events, pace-hourly) ask
/// for it; beacons and search ignore it. Claude files of every root are
/// claimed before any Antigravity transcript, as in cpp/discovery.hpp.
pub fn discoverGroups(alloc: Allocator, roots: []const ResolvedRoot, earliest: f64, include_antigravity: bool) !FileMap {
    var map = FileMap.init(alloc);
    var claimed = std.StringHashMap(void).init(alloc);
    for (roots) |root| {
        const root_path = root.path;
        var skipped_suffixes: u64 = 0;
        var per_root = discoverOneRoot(alloc, root_path, earliest, &skipped_suffixes) catch continue;
        defer per_root.deinit();
        try claimGroups(alloc, &map, &claimed, &per_root);
        if (root.from_archive and skipped_suffixes > 0) {
            const message = try std.fmt.allocPrint(
                alloc,
                "walker: {s}: skipped {d} files with an unrecognized suffix\n",
                .{ root_path, skipped_suffixes },
            );
            writeStderr(message);
        }
    }
    if (include_antigravity) {
        for (roots) |root| {
            var per_root = discoverAntigravityOneRoot(alloc, root.path, earliest) catch continue;
            defer per_root.deinit();
            try claimGroups(alloc, &map, &claimed, &per_root);
        }
    }
    var groups = map.iterator();
    while (groups.next()) |group| {
        const key = group.key_ptr.*;
        const session_id = key[(std.mem.indexOfScalar(u8, key, 0) orelse 0) + 1 ..];
        sortGroupPaths(session_id, group.value_ptr.items);
    }
    return map;
}

/// SPEC "Discovery": a group walks its parent transcript `<session_id>.jsonl`
/// first, then the other files in ascending byte order of file name, an
/// archive `.jsonl.zst` file ordering by its `.jsonl` name. Directory
/// enumeration order (getdents64, readdir, FindFirstFileW) is unspecified, and
/// the first copy of a message id is the one that counts, so it must not leak.
pub fn sortGroupPaths(session_id: []const u8, paths: [][]const u8) void {
    std.mem.sort([]const u8, paths, session_id, groupPathLessThan);
}

fn logicalName(path: []const u8) []const u8 {
    const name = std.fs.path.basename(path);
    return if (archive.isCompressedTranscript(name)) name[0 .. name.len - ".zst".len] else name;
}

fn isParentTranscript(session_id: []const u8, path: []const u8) bool {
    const name = logicalName(path);
    return std.mem.startsWith(u8, name, session_id) and std.mem.eql(u8, name[session_id.len..], archive.transcript_suffix);
}

fn groupPathLessThan(session_id: []const u8, left: []const u8, right: []const u8) bool {
    const left_is_parent = isParentTranscript(session_id, left);
    if (left_is_parent != isParentTranscript(session_id, right)) return left_is_parent;
    return std.mem.lessThan(u8, logicalName(left), logicalName(right));
}

/// Merge one root's groups into `map`, keeping the first file to claim each
/// session key. per_root keys are already "slug\x00sid"; the claim key appends
/// the agent id so a parent and its subagents claim separately.
fn claimGroups(alloc: Allocator, map: *FileMap, claimed: *std.StringHashMap(void), per_root: *FileMap) !void {
    var it = per_root.iterator();
    while (it.next()) |kv| {
        for (kv.value_ptr.*.items) |path| {
            const base = std.fs.path.basename(path);
            const agent_id = archive.subagentAgentId(base) orelse "";
            const claim_key = try std.fmt.allocPrint(alloc, "{s}\x00{s}", .{ kv.key_ptr.*, agent_id });
            if (claimed.contains(claim_key)) continue;
            try claimed.put(claim_key, {});
            const new_key = try alloc.dupe(u8, kv.key_ptr.*);
            const gop = try map.getOrPut(new_key);
            if (!gop.found_existing) gop.value_ptr.* = .empty;
            try gop.value_ptr.*.append(alloc, path);
        }
    }
}

/// True when `path` names a regular file (not a directory or missing).
fn isRegularFile(path: []const u8) bool {
    var arena = std.heap.ArenaAllocator.init(std.heap.page_allocator);
    defer arena.deinit();
    const alloc = arena.allocator();
    if (is_windows) {
        const wide_path = widePath(alloc, path) catch return false;
        var info: platform.WIN32_FILE_ATTRIBUTE_DATA = undefined;
        if (platform.GetFileAttributesExW(wide_path.ptr, 0, &info) == 0) return false;
        return (info.dwFileAttributes & platform.FILE_ATTRIBUTE_DIRECTORY) == 0;
    } else if (is_darwin) {
        const terminated_path = alloc.dupeSentinel(u8, path, 0) catch return false;
        var status: std.c.Stat = undefined;
        if (std.c.fstatat(std.c.AT.FDCWD, terminated_path, &status, 0) != 0) return false;
        return (status.mode & 0o170000) == 0o100000;
    } else {
        const linux = platform.linux;
        const terminated_path = alloc.dupeSentinel(u8, path, 0) catch return false;
        var statx_buf: linux.Statx = std.mem.zeroes(linux.Statx);
        const result = linux.statx(linux.AT.FDCWD, terminated_path, 0, .{}, &statx_buf);
        const signed: isize = @bitCast(result);
        if (signed < 0) return false;
        return (statx_buf.mode & 0o170000) == 0o100000;
    }
}

/// Antigravity layout: a directory directly under `root_path` that holds
/// .system_generated/logs/transcript.jsonl is one session, keyed
/// ("antigravity", <directory name>). The same mtime prune applies. The
/// directory listing goes through listSubdirectories, so it works on every
/// platform walker (getdents64, FindFirstFileW, libc readdir).
pub fn discoverAntigravityOneRoot(alloc: Allocator, root_path: []const u8, earliest: f64) !FileMap {
    var map = FileMap.init(alloc);
    const brain_dirs = try listSubdirectories(alloc, root_path);
    for (brain_dirs) |brain_dir| {
        const path = try std.fmt.allocPrint(alloc, "{s}{c}.system_generated{c}logs{c}transcript.jsonl", .{ brain_dir, PATH_SEP, PATH_SEP, PATH_SEP });
        if (!isRegularFile(path) or !mtimeOk(alloc, path, earliest)) {
            alloc.free(path);
            continue;
        }
        try addFile(alloc, &map, "antigravity", std.fs.path.basename(brain_dir), path);
    }
    return map;
}

/// Single-root discovery.
pub fn discoverOneRoot(alloc: Allocator, root_path: []const u8, earliest: f64, skipped_suffixes: *u64) !FileMap {
    if (is_windows) {
        return discoverWindows(alloc, root_path, earliest, skipped_suffixes);
    } else if (is_darwin) {
        return discoverDarwin(alloc, root_path, earliest, skipped_suffixes);
    } else {
        return discoverLinux(alloc, root_path, earliest, skipped_suffixes);
    }
}

// Darwin directory walk uses libc opendir/readdir/closedir.
// Mirrors the structure of discoverLinux below.
fn discoverDarwin(alloc: Allocator, root_path: []const u8, earliest: f64, skipped_suffixes: *u64) !FileMap {
    var map = FileMap.init(alloc);
    const root_z = try alloc.dupeSentinel(u8, root_path, 0);
    defer alloc.free(root_z);
    const root_dir = std.c.opendir(root_z) orelse return map;
    defer _ = std.c.closedir(root_dir);

    while (std.c.readdir(root_dir)) |ent| {
        if (ent.type != std.c.DT.DIR) continue;
        const name_ptr: [*:0]const u8 = @ptrCast(&ent.name);
        const slug = std.mem.span(name_ptr);
        if (slug.len == 0) continue;
        if (slug[0] == '.' and (slug.len == 1 or (slug.len == 2 and slug[1] == '.'))) continue;

        const slug_dir = try std.fmt.allocPrint(alloc, "{s}/{s}", .{ root_path, slug });
        try scanSlugDirDarwin(alloc, &map, slug, slug_dir, earliest, skipped_suffixes);
    }
    return map;
}

fn scanSlugDirDarwin(alloc: Allocator, map: *FileMap, slug: []const u8, slug_dir: []const u8, earliest: f64, skipped_suffixes: *u64) !void {
    const slug_z = try alloc.dupeSentinel(u8, slug_dir, 0);
    defer alloc.free(slug_z);
    const dir = std.c.opendir(slug_z) orelse return;
    defer _ = std.c.closedir(dir);

    while (std.c.readdir(dir)) |ent| {
        const name_ptr: [*:0]const u8 = @ptrCast(&ent.name);
        const name = std.mem.span(name_ptr);
        if (name.len == 0) continue;
        if (name[0] == '.' and (name.len == 1 or (name.len == 2 and name[1] == '.'))) continue;

        if (ent.type == std.c.DT.REG or ent.type == std.c.DT.UNKNOWN) {
            if (archive.parentSessionId(name)) |sid| {
                const path = try std.fmt.allocPrint(alloc, "{s}/{s}", .{ slug_dir, name });
                if (!mtimeOk(alloc, path, earliest)) {
                    alloc.free(path);
                    continue;
                }
                try addFile(alloc, map, slug, sid, path);
            } else {
                skipped_suffixes.* += 1;
            }
        } else if (ent.type == std.c.DT.DIR) {
            const subagents_dir = try std.fmt.allocPrint(alloc, "{s}/{s}/subagents", .{ slug_dir, name });
            try scanSubagentsDarwin(alloc, map, slug, name, subagents_dir, earliest, skipped_suffixes);
        }
    }
}

fn scanSubagentsDarwin(alloc: Allocator, map: *FileMap, slug: []const u8, sid: []const u8, subagents_dir: []const u8, earliest: f64, skipped_suffixes: *u64) !void {
    const sub_z = try alloc.dupeSentinel(u8, subagents_dir, 0);
    defer alloc.free(sub_z);
    const dir = std.c.opendir(sub_z) orelse return;
    defer _ = std.c.closedir(dir);

    while (std.c.readdir(dir)) |ent| {
        if (ent.type != std.c.DT.REG and ent.type != std.c.DT.UNKNOWN) continue;
        const name_ptr: [*:0]const u8 = @ptrCast(&ent.name);
        const aname = std.mem.span(name_ptr);
        const agent_id = archive.subagentAgentId(aname) orelse {
            skipped_suffixes.* += 1;
            continue;
        };
        _ = agent_id;

        const path = try std.fmt.allocPrint(alloc, "{s}/{s}", .{ subagents_dir, aname });
        if (!mtimeOk(alloc, path, earliest)) {
            alloc.free(path);
            continue;
        }
        try addFile(alloc, map, slug, sid, path);
    }
}

fn discoverLinux(alloc: Allocator, root_path: []const u8, earliest: f64, skipped_suffixes: *u64) !FileMap {
    const linux = platform.linux;
    var map = FileMap.init(alloc);

    const root_z = try alloc.dupeSentinel(u8, root_path, 0);
    defer alloc.free(root_z);
    const root_fd_ret = linux.openat(linux.AT.FDCWD, root_z, .{ .DIRECTORY = true }, 0);
    const root_fd: i32 = @bitCast(@as(u32, @truncate(root_fd_ret)));
    if (root_fd < 0) return map;
    defer _ = linux.close(root_fd);

    // Iterate slug directories
    var dent_buf: [8192]u8 = undefined;
    while (true) {
        const n = linux.getdents64(root_fd, &dent_buf, dent_buf.len);
        const signed: isize = @bitCast(n);
        if (signed <= 0) break;

        var offset: usize = 0;
        while (offset < n) {
            const entry = @as(*align(1) const linux.dirent64, @ptrCast(&dent_buf[offset]));
            offset += entry.reclen;

            if (entry.type != linux.DT.DIR) continue;
            const name_ptr: [*:0]const u8 = @ptrCast(&entry.name);
            const slug = std.mem.span(name_ptr);
            if (slug.len == 0) continue;
            if (slug[0] == '.' and (slug.len == 1 or (slug.len == 2 and slug[1] == '.'))) continue;

            const slug_dir = try std.fmt.allocPrint(alloc, "{s}/{s}", .{ root_path, slug });

            // Scan for parent .jsonl files and session dirs
            try scanSlugDir(alloc, &map, slug, slug_dir, earliest, skipped_suffixes);
        }
    }
    return map;
}

fn scanSlugDir(alloc: Allocator, map: *FileMap, slug: []const u8, slug_dir: []const u8, earliest: f64, skipped_suffixes: *u64) !void {
    const linux = platform.linux;
    const slug_z = try alloc.dupeSentinel(u8, slug_dir, 0);
    defer alloc.free(slug_z);
    const slug_fd: i32 = @bitCast(@as(u32, @truncate(linux.openat(linux.AT.FDCWD, slug_z, .{ .DIRECTORY = true }, 0))));
    if (slug_fd < 0) return;
    defer _ = linux.close(slug_fd);

    var dent_buf: [8192]u8 = undefined;
    while (true) {
        const n = linux.getdents64(slug_fd, &dent_buf, dent_buf.len);
        const signed: isize = @bitCast(n);
        if (signed <= 0) break;

        var offset: usize = 0;
        while (offset < n) {
            const entry = @as(*align(1) const linux.dirent64, @ptrCast(&dent_buf[offset]));
            offset += entry.reclen;

            const name_ptr: [*:0]const u8 = @ptrCast(&entry.name);
            const name = std.mem.span(name_ptr);
            if (name.len == 0) continue;
            if (name[0] == '.' and (name.len == 1 or (name.len == 2 and name[1] == '.'))) continue;

            if (entry.type == linux.DT.REG or entry.type == linux.DT.UNKNOWN) {
                if (archive.parentSessionId(name)) |sid| {
                    const path = try std.fmt.allocPrint(alloc, "{s}/{s}", .{ slug_dir, name });
                    if (!mtimeOk(alloc, path, earliest)) {
                        alloc.free(path);
                        continue;
                    }
                    try addFile(alloc, map, slug, sid, path);
                } else {
                    skipped_suffixes.* += 1;
                }
            } else if (entry.type == linux.DT.DIR) {
                const sid = name;
                const subagents_dir = try std.fmt.allocPrint(alloc, "{s}/{s}/subagents", .{ slug_dir, sid });
                try scanSubagents(alloc, map, slug, sid, subagents_dir, earliest, skipped_suffixes);
            }
        }
    }
}

fn scanSubagents(alloc: Allocator, map: *FileMap, slug: []const u8, sid: []const u8, subagents_dir: []const u8, earliest: f64, skipped_suffixes: *u64) !void {
    const linux = platform.linux;
    const sub_z = try alloc.dupeSentinel(u8, subagents_dir, 0);
    defer alloc.free(sub_z);
    const sub_fd: i32 = @bitCast(@as(u32, @truncate(linux.openat(linux.AT.FDCWD, sub_z, .{ .DIRECTORY = true }, 0))));
    if (sub_fd < 0) return;
    defer _ = linux.close(sub_fd);

    var dent_buf: [8192]u8 = undefined;
    while (true) {
        const n = linux.getdents64(sub_fd, &dent_buf, dent_buf.len);
        const signed: isize = @bitCast(n);
        if (signed <= 0) break;

        var offset: usize = 0;
        while (offset < n) {
            const entry = @as(*align(1) const linux.dirent64, @ptrCast(&dent_buf[offset]));
            offset += entry.reclen;

            if (entry.type != linux.DT.REG and entry.type != linux.DT.UNKNOWN) {
                continue;
            }
            const name_ptr: [*:0]const u8 = @ptrCast(&entry.name);
            const aname = std.mem.span(name_ptr);
            const agent_id = archive.subagentAgentId(aname) orelse {
                skipped_suffixes.* += 1;
                continue;
            };
            _ = agent_id;

            const path = try std.fmt.allocPrint(alloc, "{s}/{s}", .{ subagents_dir, aname });
            if (!mtimeOk(alloc, path, earliest)) {
                alloc.free(path);
                continue;
            }
            try addFile(alloc, map, slug, sid, path);
        }
    }
}

fn discoverWindows(alloc: Allocator, root_path: []const u8, earliest: f64, skipped_suffixes: *u64) !FileMap {
    var map = FileMap.init(alloc);

    const slug_pattern = try std.fmt.allocPrint(alloc, "{s}\\*", .{root_path});
    const slug_entries = try findFilesWin(alloc, slug_pattern);

    for (slug_entries.items) |se| {
        if (se.dwFileAttributes & platform.FILE_ATTRIBUTE_DIRECTORY == 0) continue;
        const slug_w = std.mem.span(@as([*:0]const u16, @ptrCast(&se.cFileName)));
        if (slug_w.len == 0) continue;
        if (slug_w.len == 1 and slug_w[0] == '.') continue;
        if (slug_w.len == 2 and slug_w[0] == '.' and slug_w[1] == '.') continue;
        const slug = try std.unicode.utf16LeToUtf8Alloc(alloc, slug_w);
        const slug_dir = try std.fmt.allocPrint(alloc, "{s}\\{s}", .{ root_path, slug });

        // One listing of the slug directory serves both passes below (files,
        // then session directories), and the mtime prune reads the listing's
        // own last-write time instead of a second attribute query per file,
        // as Rust's DirEntry::metadata and search.zig's Windows walk do.
        const slug_dir_pattern = try std.fmt.allocPrint(alloc, "{s}\\*", .{slug_dir});
        const slug_dir_entries = try findFilesWin(alloc, slug_dir_pattern);
        {
            for (slug_dir_entries.items) |e| {
                if (e.dwFileAttributes & platform.FILE_ATTRIBUTE_DIRECTORY != 0) continue;
                const name_w = std.mem.span(@as([*:0]const u16, @ptrCast(&e.cFileName)));
                const name = try std.unicode.utf16LeToUtf8Alloc(alloc, name_w);
                defer alloc.free(name);
                if (archive.parentSessionId(name)) |sid| {
                    if (!findDataMtimeOk(e, earliest)) continue;
                    const path = try std.fmt.allocPrint(alloc, "{s}\\{s}", .{ slug_dir, name });
                    try addFile(alloc, &map, slug, sid, path);
                } else {
                    skipped_suffixes.* += 1;
                }
            }
        }
        {
            for (slug_dir_entries.items) |se2| {
                if (se2.dwFileAttributes & platform.FILE_ATTRIBUTE_DIRECTORY == 0) continue;
                const sid_w = std.mem.span(@as([*:0]const u16, @ptrCast(&se2.cFileName)));
                if (sid_w.len == 0) continue;
                if (sid_w.len == 1 and sid_w[0] == '.') continue;
                if (sid_w.len == 2 and sid_w[0] == '.' and sid_w[1] == '.') continue;
                const sid = try std.unicode.utf16LeToUtf8Alloc(alloc, sid_w);
                const sub_pat = try std.fmt.allocPrint(alloc, "{s}\\{s}\\subagents\\agent-*", .{ slug_dir, sid });
                const sub_entries = try findFilesWin(alloc, sub_pat);
                for (sub_entries.items) |ae| {
                    if (ae.dwFileAttributes & platform.FILE_ATTRIBUTE_DIRECTORY != 0) continue;
                    const aname_w = std.mem.span(@as([*:0]const u16, @ptrCast(&ae.cFileName)));
                    const aname = try std.unicode.utf16LeToUtf8Alloc(alloc, aname_w);
                    defer alloc.free(aname);
                    const agent_id = archive.subagentAgentId(aname) orelse {
                        skipped_suffixes.* += 1;
                        continue;
                    };
                    _ = agent_id;
                    if (!findDataMtimeOk(ae, earliest)) continue;
                    const path = try std.fmt.allocPrint(alloc, "{s}\\{s}\\subagents\\{s}", .{ slug_dir, sid, aname });
                    try addFile(alloc, &map, slug, sid, path);
                }
            }
        }
    }
    return map;
}

/// The mtime prune for a file found by a directory listing: the listing
/// already carries the last-write time, so no per-file query is needed.
fn findDataMtimeOk(entry: platform.WIN32_FIND_DATAW, earliest: f64) bool {
    return entry.ftLastWriteTime.toUnix() >= earliest;
}

fn findFilesWin(alloc: Allocator, pat: []const u8) !std.ArrayList(platform.WIN32_FIND_DATAW) {
    var list: std.ArrayList(platform.WIN32_FIND_DATAW) = .empty;
    if (!is_windows) return list;
    const wide_pattern = try widePath(alloc, pat);
    var fd: platform.WIN32_FIND_DATAW = undefined;
    const h = platform.FindFirstFileW(wide_pattern.ptr, &fd) orelse return list;
    if (h == platform.INVALID_HANDLE_VALUE) return list;
    defer _ = platform.FindClose(h);
    while (true) {
        try list.append(alloc, fd);
        if (platform.FindNextFileW(h, &fd) == 0) break;
    }
    return list;
}

// ─── Worker pool ─────────────────────────────────────────────────────────────

const Spinlock = struct {
    state: std.atomic.Value(u32) = .init(0),

    fn lock(self: *Spinlock) void {
        while (self.state.cmpxchgWeak(0, 1, .acquire, .monotonic) != null) {
            std.atomic.spinLoopHint();
        }
    }
    fn unlock(self: *Spinlock) void {
        self.state.store(0, .release);
    }
};

const Accum = struct {
    trailing: f64 = 0.0,
    window: f64 = 0.0,
    spin: Spinlock = .{},
    fn add(self: *Accum, p: Pair) void {
        self.spin.lock();
        defer self.spin.unlock();
        self.trailing += p.trailing;
        self.window += p.window;
    }
};

const Queue = struct {
    items: []const []const []const u8,
    cur: std.atomic.Value(usize),
    fn init(items: []const []const []const u8) Queue {
        return .{ .items = items, .cur = .init(0) };
    }
    fn pop(self: *Queue) ?[]const []const u8 {
        const i = self.cur.fetchAdd(1, .seq_cst);
        return if (i < self.items.len) self.items[i] else null;
    }
};

const Wctx = struct { q: *Queue, acc: *Accum, pc: f64, ws: f64 };

fn doWork(ctx: Wctx) void {
    var arena = std.heap.ArenaAllocator.init(std.heap.page_allocator);
    defer arena.deinit();
    var file_arena = std.heap.ArenaAllocator.init(std.heap.page_allocator);
    defer file_arena.deinit();
    while (ctx.q.pop()) |paths| {
        _ = arena.reset(.retain_capacity);
        ctx.acc.add(walkGroup(arena.allocator(), &file_arena, paths, ctx.pc, ctx.ws));
    }
}

// ─── main ────────────────────────────────────────────────────────────────────

pub fn main() !void {
    const gpa = std.heap.smp_allocator;
    var dispatch_arena = std.heap.ArenaAllocator.init(gpa);
    defer dispatch_arena.deinit();
    const dispatch_alloc = dispatch_arena.allocator();

    const argv = try getArgs(dispatch_alloc);
    if (wantsHelp(argv)) {
        writeStdout(HELP);
        std.process.exit(0);
    }
    // Subcommand routing: "cost", "beacons-latest", "beacons-history" route
    // to the matching impl. Bare flag invocation (first arg starts with "-")
    // or no args at all routes to cost mode for back-compat.
    const subcommand: []const u8 = blk: {
        if (argv.len == 0) break :blk "cost";
        const first = argv[0];
        if (std.mem.eql(u8, first, "cost")) break :blk "cost";
        if (std.mem.eql(u8, first, "beacons-latest")) break :blk "beacons-latest";
        if (std.mem.eql(u8, first, "beacons-history")) break :blk "beacons-history";
        if (std.mem.eql(u8, first, "search")) break :blk "search";
        if (std.mem.eql(u8, first, "events")) break :blk "events";
        if (std.mem.eql(u8, first, "pace-hourly")) break :blk "pace-hourly";
        if (first.len > 0 and first[0] == '-') break :blk "cost";
        std.debug.print("walker: unknown subcommand: {s}\n", .{first});
        usagePointer();
        std.process.exit(2);
    };
    const rest: [][]const u8 = if (std.mem.eql(u8, subcommand, "cost") and (argv.len == 0 or argv[0].len == 0 or argv[0][0] == '-'))
        argv
    else
        argv[1..];

    if (std.mem.eql(u8, subcommand, "beacons-latest")) {
        return beacons.runLatest(gpa, rest);
    }
    if (std.mem.eql(u8, subcommand, "beacons-history")) {
        return beacons.runHistory(gpa, rest);
    }
    if (std.mem.eql(u8, subcommand, "search")) {
        return search.run(gpa, rest);
    }
    if (std.mem.eql(u8, subcommand, "events")) {
        return events.run(gpa, rest);
    }
    if (std.mem.eql(u8, subcommand, "pace-hourly")) {
        return pace_hourly.run(gpa, rest);
    }
    return runCost(gpa, rest);
}

fn runCost(gpa: Allocator, args: [][]const u8) !void {
    const t0 = perfNow();
    const frq = perfFreq();

    var arena = std.heap.ArenaAllocator.init(gpa);
    defer arena.deinit();
    const alloc = arena.allocator();

    const cli = try parseCli(alloc, args);
    const now: f64 = cli.now orelse nowUnix();
    const pc = now - @as(f64, @floatFromInt(cli.period));
    const earliest = @min(pc, cli.win_start);

    const primary = if (cli.root) |r| try alloc.dupe(u8, r) else try defaultRoot(alloc);
    const roots = try walker_roots.resolveRoots(alloc, primary, cli.root != null, cli.extra_roots, cli.archive_roots, cli.read_config);

    var grp_map = try discoverGroups(alloc, roots, earliest, true);

    const ngroups = grp_map.count();
    var nfiles: usize = 0;
    var grp_list: std.ArrayList([]const []const u8) = .empty;
    var vi = grp_map.valueIterator();
    while (vi.next()) |list| {
        nfiles += list.items.len;
        try grp_list.append(alloc, list.items);
    }

    var queue = Queue.init(grp_list.items);
    var accum = Accum{};

    const ncpu = std.Thread.getCpuCount() catch 4;
    const nw = @min(8, ncpu);
    const wctx = Wctx{ .q = &queue, .acc = &accum, .pc = pc, .ws = cli.win_start };
    {
        // The deferred join also runs when a later spawn fails, so no started
        // worker outlives the queue, accumulator and arena it reads.
        var threads = try std.ArrayList(std.Thread).initCapacity(alloc, nw);
        defer for (threads.items) |thread| thread.join();
        for (0..nw) |_| threads.appendAssumeCapacity(try std.Thread.spawn(.{}, doWork, .{wctx}));
    }

    const elapsed_ms: u64 = @intCast(@divTrunc((perfNow() - t0) * 1000, frq));

    var out_buf: [256]u8 = undefined;
    const out_str = std.fmt.bufPrint(&out_buf, "{{\"trailing_usd\":{d:.6},\"window_usd\":{d:.6},\"files_walked\":{d},\"groups\":{d},\"elapsed_ms\":{d}}}\n", .{ accum.trailing, accum.window, nfiles, ngroups, elapsed_ms }) catch "{}";
    writeStdout(out_str);
}
