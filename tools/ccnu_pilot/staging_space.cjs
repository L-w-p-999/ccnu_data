// 按批次核对浏览器暂存目录和所在磁盘的余量。
const { readdirSync, statSync, statfsSync } = require("node:fs");
const { join, relative, sep } = require("node:path");

const checkIntervalMs = 200;
const maxConsecutiveFailures = 25;

function isTransientFsError(error, platform = process.platform) {
  // Windows 待删除或被安全扫描短暂占用的文件仍可能出现在枚举结果中，随后 stat/scandir 会返回 EPERM/EBUSY。
  if (!error) return false;
  if (["ENOENT", "EBUSY"].includes(error.code)) return true;
  if (platform === "win32" && ["EPERM", "EACCES"].includes(error.code)) {
    return ["stat", "lstat", "scandir", "open"].includes(error.syscall);
  }
  return false;
}

function isBrowserProfileEntry(rootDirectory, fullPath) {
  // Edge/Chromium 在受控暂存目录内创建的临时配置与缓存子目录常出现短生命周期 .tmp 文件。
  const rel = relative(rootDirectory, fullPath);
  if (!rel || rel.startsWith("..")) return false;
  const topSegment = rel.split(sep)[0];
  return /^(?:playwright_chromiumdev_profile-|scoped_dir)/i.test(topSegment);
}

function stagingSize(directory, ops = {}) {
  // 下载文件、浏览器配置和另存副本都在暂存目录内，按实际字节数统计。
  const readDir = ops.readdirSync || readdirSync;
  const statFile = ops.statSync || statSync;
  const platform = ops.platform ?? process.platform;
  const isTransient = ops.isTransientFsError || (error => isTransientFsError(error, platform));
  let bytes = 0;
  const stack = [directory];
  while (stack.length) {
    const current = stack.pop();
    let entries;
    try {
      entries = readDir(current, { withFileTypes: true });
    } catch (error) {
      if (current !== directory && isBrowserProfileEntry(directory, current) && isTransient(error)) {
        continue;
      }
      throw error;
    }
    for (const entry of entries) {
      const fullPath = join(current, entry.name);
      if (entry.isDirectory()) {
        stack.push(fullPath);
        continue;
      }
      if (!entry.isFile()) continue;
      let file;
      try {
        file = statFile(fullPath, { throwIfNoEntry: false });
      } catch (error) {
        if (isBrowserProfileEntry(directory, fullPath) && isTransient(error)) {
          continue;
        }
        throw error;
      }
      bytes += file?.size || 0;
    }
  }
  return bytes;
}

function canRetry(error, platform = process.platform) {
  return isTransientFsError(error, platform);
}

function watchStaging(directory, budget, reserve, headroom, onStop, options = {}) {
  const intervalMs = options.checkIntervalMs ?? checkIntervalMs;
  const maxFailures = options.maxConsecutiveFailures ?? maxConsecutiveFailures;
  const platform = options.platform ?? process.platform;
  const statfs = options.statfsSync || statfsSync;
  const measureSize = options.stagingSize || (dir => stagingSize(dir, { ...options, platform }));
  let failures = 0;
  const timer = setInterval(() => {
    let failure;
    try {
      // 先检查磁盘余量，目录统计即使遇到短暂错误也不能掩盖磁盘余量不足。
      const { bavail, bsize } = statfs(directory);
      if (bavail * bsize < reserve + headroom || measureSize(directory) > budget - headroom) {
        failure = { spaceStatus: "浏览器暂存达到空间预算" };
      }
      failures = 0;
    } catch (error) {
      // 新一轮扫描成功后清零。连续失败达到上限时停止下载并保留原始文件系统异常。
      failures += 1;
      if (canRetry(error, platform) && failures < maxFailures) return;
      failure = { spaceStatus: "浏览器暂存无法核对", spaceDetail: error.message };
    }
    if (failure) {
      clearInterval(timer);
      onStop(failure);
    }
  }, intervalMs);
  return () => clearInterval(timer);
}

module.exports = { watchStaging, stagingSize, isTransientFsError, isBrowserProfileEntry };
