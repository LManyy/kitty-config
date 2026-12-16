#!/usr/bin/env bash
set -euo pipefail

# 将 ~/.config/kitty 下的核心配置、JSON 配置与脚本备份至当前仓库

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
KITTY_CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/kitty"

BACKUP_FILES=(
    "current-theme.conf"
)

CONFIG_FILES=(
    "config/keybindings_config.json"
    "config/launcher_config.json"
)

SCRIPT_FILES=(
    "scripts/keybindings_help.py"
    "scripts/launcher.py"
)

if [[ ! -d "$KITTY_CONFIG_DIR" ]]; then
    echo "[ERROR] 未找到 Kitty 配置目录: $KITTY_CONFIG_DIR" >&2
    exit 1
fi

echo "[INFO] 开始备份 Kitty 配置至: $REPO_DIR"

KITTY_CONF_SRC="$KITTY_CONFIG_DIR/kitty.conf"
KITTY_CONF_DST="$REPO_DIR/backup/kitty.conf"
mkdir -p "$REPO_DIR/backup"
if [[ -f "$KITTY_CONF_SRC" ]]; then
    start_line="$(grep -nE '^#{60,}$' "$KITTY_CONF_SRC" | head -n 1 | cut -d: -f1 || true)"
    if [[ -n "$start_line" ]]; then
        tail -n "+$start_line" "$KITTY_CONF_SRC" > "$KITTY_CONF_DST"
        chmod 644 "$KITTY_CONF_DST"
        echo "[INFO] 已截取备份配置文件: backup/kitty.conf（自第 ${start_line} 行分隔符起）"
    else
        echo "[ERROR] 未在 kitty.conf 中找到连续 # 分隔行，跳过截取备份" >&2
        exit 1
    fi
else
    echo "[WARN] 跳过不存在的配置文件: $KITTY_CONF_SRC"
fi

for file in "${BACKUP_FILES[@]}"; do
    src="$KITTY_CONFIG_DIR/$file"
    dst="$REPO_DIR/backup/$file"
    if [[ -f "$src" ]]; then
        install -Dm644 "$src" "$dst"
        echo "[INFO] 已备份原生配置: backup/$file"
    else
        echo "[WARN] 跳过不存在的原生配置: $src"
    fi
done

for file in "${CONFIG_FILES[@]}"; do
    src="$KITTY_CONFIG_DIR/$file"
    dst="$REPO_DIR/$file"
    if [[ -f "$src" ]]; then
        install -Dm644 "$src" "$dst"
        echo "[INFO] 已备份配置文件: $file"
    else
        echo "[WARN] 跳过不存在的配置文件: $src"
    fi
done

for file in "${SCRIPT_FILES[@]}"; do
    src="$KITTY_CONFIG_DIR/$file"
    dst="$REPO_DIR/$file"
    if [[ -f "$src" ]]; then
        install -Dm755 "$src" "$dst"
        echo "[INFO] 已备份脚本文件: $file"
    else
        echo "[WARN] 跳过不存在的脚本文件: $src"
    fi
done

echo "[INFO] Kitty 配置备份完成"
