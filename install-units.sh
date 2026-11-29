#!/usr/bin/env bash
# 把仓库里的 systemd 单元同步到 /etc/systemd/system 并 reload。
#
# 为什么需要它：单元文件只改仓库不会生效——已安装的副本会一直用旧路径。
# 2026-11-24 的实例：仓库里 6 个 tianjige 单元早已指向 tianjige-mcp/report，
# 但 /etc 里仍指向不存在的 /vol1/1000/program/tianjige/report，systemd 不建
# 父目录，于是「timer 在转、runner 起不来」，journalctl 还是空的
# （实测 ExecMainStatus=209 = EXIT_STDOUT，一行日志都没写出来）。
#
# 用法：
#   bash install-units.sh --dry        # 只列出差异，不动系统
#   bash install-units.sh --selftest   # 只跑自检，不碰 /etc
#   sudo bash install-units.sh         # 实际安装
set -u

SELF_DIR="$(cd "$(dirname "$0")" && pwd)"
SRC="$SELF_DIR/systemd"
DST="/etc/systemd/system"

# 参数必须先判定：--dry / --selftest 都不许走进安装循环。
case "${1:-}" in
  "")          MODE=install ;;
  --dry)       MODE=dry ;;
  --selftest)  MODE=selftest ;;
  *) echo "未知参数: $1（可用: --dry / --selftest）"; exit 2 ;;
esac

[ -d "$SRC" ] || { echo "缺少 $SRC"; exit 2; }

selftest() {
  # 断言三件过去真出过事的东西，不是走过场。
  local fail=0 f d out
  # 1) 每个 service 必须有 User=（缺了就以 root 跑；2026-11-24 的 4 个 peanut 单元就是这样）
  for f in "$SRC"/*.service; do
    grep -q '^User=' "$f" || { echo "FAIL 缺 User=: $(basename "$f")"; fail=1; }
  done
  # 2) 不许有指向不存在仓库的日志目录（systemd 不建父目录，服务会 209 退出）
  for f in "$SRC"/*.service; do
    for d in $(sed -n 's#^.*append:##p' "$f" | sed 's#/[^/]*$##' | sort -u); do
      [ -d "$d" ] || { echo "FAIL 日志目录不存在: $d ($(basename "$f"))"; fail=1; }
    done
  done
  # 3) 每个单元 systemd 能解析（IOSchedulingClass=besteffort 拼错会被静默忽略，只有 verify 会报）
  for f in "$SRC"/*.service "$SRC"/*.timer; do
    out=$(systemd-analyze verify "$f" 2>&1 | grep -v 'rc-local' | grep -v 'marked executable' | grep -v '^$')
    [ -z "$out" ] || { echo "FAIL verify $(basename "$f"): $out"; fail=1; }
  done
  [ "$fail" -eq 0 ] && echo "SELFTEST PASS" || { echo "SELFTEST FAIL"; exit 1; }
}

if [ "$MODE" = selftest ]; then
  selftest
  exit 0
fi

changed=0
for f in "$SRC"/*.service "$SRC"/*.timer; do
  [ -e "$f" ] || continue
  b="$(basename "$f")"
  if [ -f "$DST/$b" ] && cmp -s "$f" "$DST/$b"; then
    continue
  fi
  changed=$((changed + 1))
  if [ "$MODE" = dry ]; then
    if [ -f "$DST/$b" ]; then
      echo "DIFF $b"
      diff "$DST/$b" "$f" | sed 's/^/     /'
    else
      echo "NEW  $b"
    fi
  else
    install -m 644 "$f" "$DST/$b" && echo "installed $b"
  fi
done

if [ "$MODE" = dry ]; then
  echo "--- $changed 个单元需要同步（--dry，未改动系统）"
  exit 0
fi

if [ "$changed" -eq 0 ]; then
  echo "--- 全部一致，无需 reload"
  exit 0
fi

systemctl daemon-reload && echo "daemon-reload OK"
echo "--- 已同步 $changed 个单元；timer 状态："
systemctl list-timers --all 2>/dev/null | grep -E "omp-" | head -20
