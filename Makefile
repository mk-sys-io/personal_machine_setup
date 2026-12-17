# CONTRACT: sources = dotfiles/ + dev/ + tools/ + top-level config.txt.
# Nothing else in the repo is read. Run from the repo root (`make -C
# <root>` from elsewhere is equivalent); any other cwd fails loud at
# the config.txt guard below — relative source paths and
# REPO_ROOT=$(CURDIR) are only correct at the root.
# Deploy model: `dotfiles` (desktop configs, gated by `clean-stale`),
# `dev` (dev configs), `tools` (binaries);
# `all` runs all three. No inter-target deps — each target is standalone.
# Sweep manifest lives in lib/helpers/clean_stale.sh (explicit
# sweep_exclusive/sweep_additive pairs, repo-is-truth, per-app subdir
# scope): unknown = dest file not in `git ls-files <src>` for an
# exclusive pair. Usage: make dotfiles/dev/tools/all/clean-stale;
# YES=1 only (scripts/CI, incl. no-TTY runs).
-include config.txt
ifeq ($(wildcard config.txt),)
$(error config.txt missing — run from the repo root (or make -C <root>); fresh clone? try: git pull && ls config.txt)
endif

DEPLOY_DIR := $(HOME)/.config

SHELL := /bin/bash
.SHELLFLAGS := -eu -o pipefail -c
.DELETE_ON_ERROR:

.PHONY: dotfiles dev tools all clean-stale scout md-lint

# SCOPE: managed config dirs only — never $HOME top-level.
# Skeleton dirs (Downloads/Documents/Music/Pictures/Videos, owned by
# 15-home-skeleton) are outside clean-stale by design; do not add $HOME
# entries here.
# Single prompt gate: lists orphans, strict `y` deletes + exit 0 (deploy
# continues in the same run), anything else exit 1 (aborts `dotfiles`).
clean-stale:
	YES="$(YES)" bash lib/helpers/clean_stale.sh

dotfiles: clean-stale
	@echo "=== Dotfiles ==="
	# bashrc — managed content in a dedicated file, sourced from the original
	cp dotfiles/bashrc $(HOME)/.config/bashrc
	@if ! grep -qF 'source ~/.config/bashrc' $(HOME)/.bashrc 2>/dev/null; then \
		echo '[ -f ~/.config/bashrc ] && source ~/.config/bashrc' >> $(HOME)/.bashrc; \
		echo "bashrc: added source line to ~/.bashrc"; \
	fi
	# symlinks for apps that expect default locations (create BEFORE app loop)
	mkdir -p $(DEPLOY_DIR)/sway/gtklock
	ln -sfnT "$(DEPLOY_DIR)/sway/gtklock" "$(DEPLOY_DIR)/gtklock"
	# rofi/swaync live inside sway dir — symlink for default paths
	ln -sfnT "$(DEPLOY_DIR)/sway/rofi" "$(DEPLOY_DIR)/rofi"
	ln -sfnT "$(DEPLOY_DIR)/sway/swaync" "$(DEPLOY_DIR)/swaync"
	# app config dirs
	# gtklock excluded — deployed via symlinks
	# rofi/swaync excluded — deployed as part of sway
	for app in clipse gtk-3.0 gtk-4.0 kitty mpv sway waybar yazi fzf fastfetch systemd; do \
		mkdir -p $(DEPLOY_DIR)/$$app; \
		find dotfiles/$$app -mindepth 1 -maxdepth 1 -not -name '.*' \
			-exec cp -r {} $(DEPLOY_DIR)/$$app/ \;; \
	done
	# espanso — copy only on content change so the watcher doesn't restart
	# on every `make` (cp -r updates mtime even when identical, triggering
	# auto_restart + notification + Wayland detect-window flash).
	for f in $$(find dotfiles/espanso -type f -not -name '.*'); do \
		dst="$(DEPLOY_DIR)/$${f#dotfiles/}"; \
		mkdir -p "$$(dirname "$$dst")"; \
		cmp -s "$$f" "$$dst" || cp "$$f" "$$dst"; \
	done
	# starship prompt (flat file in ~/.config/)
	cp dotfiles/starship.toml $(DEPLOY_DIR)/starship.toml
	# GTK2 theme (flat file in ~/)
	cp dotfiles/gtkrc-2.0 $(HOME)/.gtkrc-2.0
	# wayland-pipewire-idle-inhibit (audio-based idle inhibitor) config
	mkdir -p $(DEPLOY_DIR)/wayland-pipewire-idle-inhibit
	cp dotfiles/wayland-pipewire-idle-inhibit/config.toml $(DEPLOY_DIR)/wayland-pipewire-idle-inhibit/config.toml
	# mime associations
	cp dotfiles/mimeapps.list $(DEPLOY_DIR)/mimeapps.list
	# desktop entry overrides (user dir takes precedence over /usr/share)
	mkdir -p $(HOME)/.local/share/applications
	cp dotfiles/applications/*.desktop $(HOME)/.local/share/applications/
	update-desktop-database $(HOME)/.local/share/applications 2>/dev/null || true
	# xdg user dirs (pinned file owned by 15-home-skeleton §15.2)
	cp dotfiles/xdg/user-dirs.dirs $(DEPLOY_DIR)/user-dirs.dirs
	# environment.d (30-C)
	mkdir -p $(DEPLOY_DIR)/environment.d
	cp dotfiles/environment.d/xdg.conf $(DEPLOY_DIR)/environment.d/xdg.conf
	# autostart (Option C: mask gnome-keyring xdg-autostart so the
	# systemd socket units are the single secrets owner)
	mkdir -p $(DEPLOY_DIR)/autostart
	cp dotfiles/autostart/* $(DEPLOY_DIR)/autostart/
	# ensure scripts are executable (cp -r may not preserve +x)
	[ -d "$(DEPLOY_DIR)/sway/scripts" ] && chmod +x "$(DEPLOY_DIR)/sway/scripts"/*
	[ -d "$(DEPLOY_DIR)/waybar/scripts" ] && chmod +x "$(DEPLOY_DIR)/waybar/scripts"/*
	# browsers (policy dirs)
	mkdir -p "$(DEPLOY_DIR)/browsers"
	[ -d "dotfiles/browsers" ] && cp -r dotfiles/browsers/* "$(DEPLOY_DIR)/browsers/"
	# linux_setup config — for runtime scripts (REPO_ROOT derived at
	# deploy time, never stored in the committed config.txt per 12 §12.3)
	mkdir -p $(DEPLOY_DIR)/linux_setup
	cp config.txt $(DEPLOY_DIR)/linux_setup/config.txt
	echo "REPO_ROOT=$(CURDIR)" >> $(DEPLOY_DIR)/linux_setup/config.txt
	# obsidian (repo-owned .obsidian/ seed → vault; note content owned by backup)
	@[ -n "$(OBSIDIAN_VAULT_PATH)" ] || { echo "OBSIDIAN_VAULT_PATH empty, aborting"; exit 1; }
	mkdir -p "$(OBSIDIAN_VAULT_PATH)/.obsidian"
	[ -d "dotfiles/obsidian" ] && cp dotfiles/obsidian/* "$(OBSIDIAN_VAULT_PATH)/.obsidian/"
	# qbittorrent — policy keys seeded/merged into the real config dir
	# (app owns the file afterwards: merge-if-absent only, never
	# overwrite a present value; skipped while qBittorrent runs
	# because the running app rewrites the conf on exit)
	@qconf="$(DEPLOY_DIR)/qBittorrent/qBittorrent.conf"; \
	if pgrep -x qbittorrent >/dev/null 2>&1; then \
		echo "qbittorrent: running — skipping config seed/merge (close qBittorrent, re-run make dotfiles)"; \
	elif [ ! -e "$$qconf" ]; then \
		mkdir -p "$$(dirname "$$qconf")"; \
		cp dotfiles/qbittorrent/qBittorrent.conf "$$qconf"; \
		echo "qbittorrent: seeded default config (first run only)"; \
	else \
		section=""; \
		while IFS= read -r line || [ -n "$$line" ]; do \
			case "$$line" in \
				\[*\]) section="$${line#\[}"; section="$${section%\]}"; continue ;; \
				*=*) key="$${line%%=*}"; \
					if ! SEC="$$section" KEY="$$key" awk 'BEGIN{cur=""} /^\[/{cur=substr($$0,2,length($$0)-2)} cur==ENVIRON["SEC"] && index($$0,ENVIRON["KEY"]"=")==1 {found=1} END{exit(found?0:1)}' "$$qconf"; then \
						if grep -qxF "[$$section]" "$$qconf"; then \
							SEC="[$$section]" NEWLINE="$$line" awk 'BEGIN{done=0} {print} $$0==ENVIRON["SEC"] && !done {print ENVIRON["NEWLINE"]; done=1}' "$$qconf" > "$$qconf.tmp" && cat "$$qconf.tmp" > "$$qconf" && rm -f "$$qconf.tmp"; \
						else \
							printf '\n[%s]\n%s\n' "$$section" "$$line" >> "$$qconf"; \
						fi; \
						echo "qbittorrent: merged missing policy key [$$section] $$key"; \
					fi ;; \
			esac; \
		done < dotfiles/qbittorrent/qBittorrent.conf; \
	fi
	@echo "Dotfiles deployed."

dev:
	@echo "=== Dev ==="
	mkdir -p $(HOME)/.cache/playwright-mcp
	mkdir -p $(DEPLOY_DIR)/opencode $(DEPLOY_DIR)/zed $(DEPLOY_DIR)/ruff $(DEPLOY_DIR)/biome $(DEPLOY_DIR)/markdownlint
	# dev/opencode/deploy/ mirrors ~/.config/opencode 1:1 except AGENTS.md,
	# which comes from dev/harness/ (dev-only docs/README/tsconfig/types stay
	# at dev/opencode/ root, never deployed). find lists only top-level
	# entries — cp -r handles recursive copy into dest
	find dev/opencode/deploy -mindepth 1 -maxdepth 1 \
		-exec cp -r {} $(DEPLOY_DIR)/opencode/ \;
	# harness-shared assets: one source, each agent's expected live path
	cp dev/harness/AGENTS.md $(DEPLOY_DIR)/opencode/AGENTS.md
	cp dev/zed/*            $(DEPLOY_DIR)/zed/
	# ruff global config → ~/.config/ruff/
	cp dev/ruff/pyproject.toml $(DEPLOY_DIR)/ruff/pyproject.toml
	# shellcheck global config → ~/.shellcheckrc (HOME wins over XDG)
	cp dev/shellcheck/.shellcheckrc $(HOME)/.shellcheckrc
	# biome shared default → ~/.config/biome/biome.json (config-home fallback;
	# no root key, no vcs)
	cp dev/biome/shared.json $(DEPLOY_DIR)/biome/biome.json
	rm -f $(HOME)/biome.json
	# markdownlint shared policy → ~/.config/markdownlint/ (hook + manual runs)
	cp dev/markdownlint/.markdownlint.jsonc $(DEPLOY_DIR)/markdownlint/.markdownlint.jsonc
	# editorconfig global default → ~/.editorconfig (root=true; repo files override)
	cp dev/editorconfig/.editorconfig $(HOME)/.editorconfig
	# --- Global git workflow (moved out of lib/50-github_setup.sh: no sudo, no net) ---
	# dev/git/ is the deployed source for BOTH gitleaks copies; the repo-root
	# .gitleaks.toml is a local-only fork and is never copied anywhere.
	@test -s dev/git/gitleaks.toml || { \
		echo "dev/git/gitleaks.toml missing or empty — refusing to deploy" >&2; exit 1; }
	mkdir -p $(DEPLOY_DIR)/git $(DEPLOY_DIR)/gitleaks $(DEPLOY_DIR)/init
	cp dev/git/ignore $(DEPLOY_DIR)/git/ignore
	# machine-wide policy: the pre-commit hook pins -c at this shared path, so
	# one versioned config covers every repo.
	cp dev/git/gitleaks.toml $(DEPLOY_DIR)/gitleaks/gitleaks.toml
	# init discovery: ~/.local/bin/init reads this and writes per-repo extenders.
	cp dev/git/gitleaks.toml $(DEPLOY_DIR)/init/gitleaks.toml
	# The hook only lands with the binary: a hook that cannot run would block
	# every commit with "gitleaks: command not found" (guard from 50-github).
	if command -v gitleaks >/dev/null 2>&1; then \
		mkdir -p $(HOME)/.git-hooks; \
		cp dev/git/pre-commit $(HOME)/.git-hooks/pre-commit; \
		chmod 755 $(HOME)/.git-hooks/pre-commit; \
		git config --global core.hooksPath $(HOME)/.git-hooks; \
	else \
		echo "gitleaks not found — skipping global pre-commit hook"; \
	fi
	# shared skill tree → ~/.agents/skills (read by OpenCode via the skills
	# config entry; Pi and Codex also scan this path)
	mkdir -p $(HOME)/.agents/skills
	cp -r dev/harness/skills/. $(HOME)/.agents/skills/
	@echo "Dev configs deployed."
tools:
	@echo "=== Tools ==="
# tools → ~/.local/bin/ (strip any extension so foo.py → foo).
	# Deleting a tool? Its ~/.local/bin name is swept by clean-stale
	# (history-derived); manual rm not needed.
	# init.sh rides this loop too: it is a plain script now, deployed verbatim.
	# Its gitleaks policy is discovered at runtime from ~/.config/init/ (make
	# dev), not baked in — so this cp is not mtime-safe, it always rewrites.
	for script in tools/*; do \
		[ -f "$$script" ] || continue; \
		name=$$(basename "$$script"); \
		name=$${name%.*}; \
		mkdir -p $(HOME)/.local/bin; \
		cp "$$script" $(HOME)/.local/bin/"$$name"; \
		chmod 755 $(HOME)/.local/bin/"$$name"; \
	done
	@echo "Tools deployed."

all: dotfiles dev tools

scout:
	$(MAKE) -C scout scout

md-lint:
	git ls-files -z -- '*.md' | xargs -0 -r npx --yes markdownlint-cli2@0.24.2 --no-globs --config dev/markdownlint/.markdownlint.jsonc --
