-- gcat.lua: Neovim frontend of gcat, a git operator agent (requires Neovim >= 0.10).
-- Loaded through ~/echo-home/.vim/mimd/vimpage_gcat (gcat1 · gcatk). When Neovim starts in a git work tree, gcat
-- starts in the background (g:gcat_autostart, default on): it watches the repository and logs every change; gcatk
-- opens its tab.
--
-- The backend (gcat.py, same folder) runs git and gh for you and for the local LLM: every change is snapshotted (op
-- log, undo at the git level: refs, HEAD, index, work tree, stashes), .git is copied to ~/tmp/dotgit/<repo>.<UTC day>
-- before the first change of the day, a chain of changes is a PLAN you review before it runs, and the current branch
-- is the context (its console, its card, what the LLM is told); a switch changes it and is kept in the trail.
--
-- gcat has its own tab page:
--     ┌─ STATUS ⎇ feat/login ─┬─ MAP ⎇ feat/login against main ───────┬─ BRANCHES ──────────────┐
--     │ ⇅ origin ↑2 · main ↓1 │   main      ╭──○── main  ↓1            │ ---- HERE ----          │
--     │ ---- STAGED 1 ----    │   fork  ──◆─┤                          │ ---- TRAIL ----         │
--     │ ● app.py      MOD +3  │   here      ╰──●──●── feat/login ↑2    │ ---- LOCAL 12 ----      │
--     │ ---- OPS ----         ├─ PLAN p2 rebase feat/login onto main ──┤  ▾ feat/ 4              │
--     │ #14 ✔ git commit …    │ ○ 1  git rebase main   ≈ conflicts …   ├─ GITHUB owner/repo ─────┤
--     ├─ COMMIT (on demand) ──┤                                        │ PRs · issues · actions  │
--     ├─ GCAT ⎇ feat/login · idle ─ ⚡ :8080 ──────────┬─ LLM ─────────┴──────┬─ IFACE ────────────┤
--     │ the branch's console: requests, git runs, answers │ the stream (💭 dim)  │ (while joined)     │
--     └─────────────────────────────────────────────────┴──────────────────────┴────────────────────┘
--   STATUS   the branch against its upstream and main, the operation in progress, conflicts, staged / not staged /
--            untracked files (chips: what changed, +lines −lines), stashes, the op log (U undoes, R redoes)
--   MAP      where things are: the branch against main (fork point, ↑ only here, ↓ new on main, predicted
--            conflicts), a commit (in main? merged by? which branches have it, first tag, PR), a file (touched here?
--            on main? deleted? its history), search results, diffs, the conflicts, a PR, an op; <BS> goes back
--   PLAN     a chain of git steps, each with why, risk and gcat's checks (conflicts predicted, refs missing, a dirty
--            tree, force pushes); you run it all, step by step, edit it, or drop it; U undoes all it did
--   BRANCHES here, the trail (the branches you were on), main, local branches grouped by prefix (feat/ fix/ …;
--            folds), ↑↓ against main, MERGED / GONE / STALE, remote-only branches, tags
--   GITHUB   the repository, this branch's PR (checks, review), open PRs, issues, Actions runs (gh)
--   COMMIT   the message editor (c, C amend, gc drafted by the LLM): :w or <C-s> commits
--
--   :Gcat [args]   start / go to the gcat tab / back (gcat1, gcatk; backend args from g:gcat_args)
--   :GcatAsk <text> type into gcat (a request, !git args, ===command) · :GcatLocate <q> · :GcatUndo [k] ·
--   :GcatRedo · :GcatCommit · :GcatPlan · :GcatStop (===x) · :GcatRepo [path] · :GcatQuit
--   :InetJoin gcat / :InetLeave gcat
--
-- Options: g:gcat_python, g:gcat_args (list), g:gcat_autostart (1), g:gcat_bottom_height (rows or a fraction; 0.3),
--          g:gcat_status_width (0.3), g:gcat_branches_width (0.27), g:gcat_github_height (0.42 of the right column),
--          g:gcat_plan_height (default: its lines, ≤ 45% of the middle column), g:gcat_commit_height (9),
--          g:gcat_llm_width (0.32), g:gcat_iface_width (0.24), g:gcat_toggle_key, g:gcat_no_autostart.
-- Keys: see the HELP block of vimpage_gcat (and ===h in GCAT).

local MODNAME = ...

do -- sourced again: a running gcat keeps its session (only its tab is shown); a stopped one gives way to this load
  local old = package.loaded.gcat
  if MODNAME == nil and type(old) == "table" then
    if type(old.running) == "function" and old.running() then
      if not vim.g.gcat_no_autostart then old.show() end
      return old
    end
    if type(old.quit) == "function" then pcall(old.quit) end
  end
end

local M = {}
local api, fn = vim.api, vim.fn
local WARN, ERROR = vim.log.levels.WARN, vim.log.levels.ERROR

local function native(path)
  if fn.has("win32") == 1 and path then
    local drive, rest = path:match("^[/\\]([a-zA-Z])[/\\](.*)$")
    if drive and fn.isdirectory(path) == 0 and fn.filereadable(path) == 0 then path = drive:upper() .. ":/" .. rest end
    path = path:gsub("\\", "/")
  end
  return path
end
local SCRIPT_DIR = native(fn.fnamemodify(debug.getinfo(1, "S").source:sub(2), ":p:h"))
local NS = api.nvim_create_namespace("gcat")
local NS_DOC = api.nvim_create_namespace("gcat_doc")
local NS_PROMPT = api.nvim_create_namespace("gcat_prompt")
local PROMPT_CHIP = " GCAT " -- one chip in GCAT's Dark (its colour says where the line goes), then a space
local PROMPT = PROMPT_CHIP .. " "
local BOTTOM = { "chat", "log", "iface" }
local BADGE = { chat = "GCAT", log = "LLM", iface = "IFACE" }
local COLOR = { chat = "Main", log = "Llm", iface = "Iface" }
local DOCS = { "status", "map", "plan", "branches", "github" }
local ORDER = { "status", "commit", "map", "plan", "branches", "github", "chat", "log", "iface" }
local S -- the session; nil when not running

-- ---------------------------------------------------------------- highlights (light first: solarized8_high)
local function set_hl()
  local d = function(name, spec) spec.default = true; api.nvim_set_hl(0, name, spec) end
  local light = vim.o.background == "light"
  local P = light and {
    Main = { bar = "#f6dccf", fg = "#4a1a08", badge = "#c2410c", on = "#fbf1c7", cbar = 224, cfg = 52, cb = 166, con = 230,
      mid = "#e8a888", mfg = "#33120a", cmid = 180, cmfg = 52 },
    Llm = { bar = "#cadbea", fg = "#0b2e3a", badge = "#076678", on = "#fbf1c7", cbar = 153, cfg = 23, cb = 24, con = 230,
      mid = "#7cacbc", mfg = "#08242e", cmid = 109, cmfg = 23 },
    Iface = { bar = "#e7cfdc", fg = "#3a1530", badge = "#8f3f71", on = "#fbf1c7", cbar = 225, cfg = 53, cb = 96, con = 230 },
    Status = { bar = "#d5e6d3", fg = "#1d3b2a", badge = "#427b58", on = "#fbf1c7", cbar = 194, cfg = 22, cb = 29, con = 230,
      mid = "#9cc3a4", mfg = "#10261a", cmid = 108, cmfg = 22 },
    Map = { bar = "#d3e8e2", fg = "#0f3a33", badge = "#2a7d6e", on = "#fbf1c7", cbar = 194, cfg = 23, cb = 30, con = 230,
      mid = "#8cc2b5", mfg = "#0a2a24", cmid = 115, cmfg = 23 },
    Plan = { bar = "#f2e5bc", fg = "#5a4209", badge = "#b57614", on = "#fbf1c7", cbar = 230, cfg = 94, cb = 136, con = 230,
      mid = "#dab979", mfg = "#3d2c05", cmid = 180, cmfg = 58 },
    Branch = { bar = "#e8dcef", fg = "#341a40", badge = "#7d4e96", on = "#fbf1c7", cbar = 225, cfg = 53, cb = 97, con = 230,
      mid = "#bf9fd0", mfg = "#26122f", cmid = 182, cmfg = 53 },
    Gh = { bar = "#dfe3e8", fg = "#1f2d3a", badge = "#4f6476", on = "#fbf1c7", cbar = 254, cfg = 236, cb = 60, con = 230,
      mid = "#a7b5c3", mfg = "#16212b", cmid = 146, cmfg = 235 },
    Commit = { bar = "#d6e4ee", fg = "#0d2d42", badge = "#2b6a94", on = "#fbf1c7", cbar = 153, cfg = 17, cb = 25, con = 230,
      mid = "#8fb6d0", mfg = "#08202f", cmid = 110, cmfg = 17 },
    Ask = { bar = "#f0d6ea", fg = "#4a1240", badge = "#a0447a", on = "#fbf1c7", cbar = 225, cfg = 53, cb = 132, con = 230 },
  } or {
    Main = { bar = "#3d2418", fg = "#f6dcc8", badge = "#f0703a", on = "#1d2021", cbar = 52, cfg = 223, cb = 209, con = 234,
      mid = "#7a3d22", mfg = "#fbe9dc", cmid = 94, cmfg = 230 },
    Llm = { bar = "#2a3b48", fg = "#d5e4ee", badge = "#83a598", on = "#1d2021", cbar = 17, cfg = 189, cb = 109, con = 234,
      mid = "#455b60", mfg = "#e4eff6", cmid = 66, cmfg = 195 },
    Iface = { bar = "#43304a", fg = "#f0d8e8", badge = "#d3869b", on = "#1d2021", cbar = 53, cfg = 225, cb = 175, con = 234 },
    Status = { bar = "#263b30", fg = "#cfe8d0", badge = "#8ec07c", on = "#1d2021", cbar = 22, cfg = 194, cb = 108, con = 234,
      mid = "#456b52", mfg = "#e6f4e2", cmid = 65, cmfg = 194 },
    Map = { bar = "#1f3a35", fg = "#cdeee6", badge = "#6fc2b0", on = "#1d2021", cbar = 23, cfg = 194, cb = 79, con = 234,
      mid = "#3c6b61", mfg = "#e2f6f0", cmid = 66, cmfg = 195 },
    Plan = { bar = "#3c3418", fg = "#f2e5bc", badge = "#fabd2f", on = "#1d2021", cbar = 58, cfg = 230, cb = 214, con = 234,
      mid = "#755d1f", mfg = "#fbf0d0", cmid = 94, cmfg = 230 },
    Branch = { bar = "#36283f", fg = "#ecdcf5", badge = "#c39bd9", on = "#1d2021", cbar = 54, cfg = 225, cb = 183, con = 234,
      mid = "#5e4470", mfg = "#f5ebfb", cmid = 96, cmfg = 231 },
    Gh = { bar = "#2b3138", fg = "#d7dee6", badge = "#9db2c6", on = "#1d2021", cbar = 236, cfg = 254, cb = 110, con = 234,
      mid = "#4a5663", mfg = "#eef2f6", cmid = 59, cmfg = 255 },
    Commit = { bar = "#22324a", fg = "#d3e3f5", badge = "#7aa7d6", on = "#1d2021", cbar = 17, cfg = 189, cb = 110, con = 234,
      mid = "#3f5878", mfg = "#e6f0fb", cmid = 60, cmfg = 195 },
    Ask = { bar = "#45203f", fg = "#f6d8ee", badge = "#e08cc4", on = "#1d2021", cbar = 53, cfg = 225, cb = 176, con = 234 },
  }
  local function dark(p)
    if light then return { bg = p.fg, fg = p.bar, bold = true, ctermbg = p.cfg, ctermfg = p.cbar, cterm = { bold = true } } end
    return { bg = p.on, fg = p.badge, bold = true, ctermbg = p.con, ctermfg = p.cb, cterm = { bold = true } }
  end
  for name, p in pairs(P) do
    d("Gcat" .. name .. "Bar", { bg = p.bar, fg = p.fg, ctermbg = p.cbar, ctermfg = p.cfg })
    d("Gcat" .. name .. "Badge", { bg = p.badge, fg = p.on, bold = true, ctermbg = p.cb, ctermfg = p.con, cterm = { bold = true } })
    d("Gcat" .. name .. "Dark", dark(p))
    if p.mid then
      d("Gcat" .. name .. "Mid", { bg = p.mid, fg = p.mfg, bold = true, ctermbg = p.cmid, ctermfg = p.cmfg, cterm = { bold = true } })
    end
  end
  d("GcatPrompt", dark(P.Main)) -- the prompt at GCAT's input line: one chip, GCAT's Dark
  d("GcatPromptAsk", dark(P.Ask)) -- … while gcat waits for you (a question, an approval, a plan, the token)
  d("GcatPromptOld", dark(P.Branch)) -- … under another branch's console (what you type goes to the current one)
  local C = light and { orange = "#af3a03", grey = "#7c6f64", fg = "#3c3836", aqua = "#427b58", yellow = "#b57614",
    green = "#79740e", red = "#9d0006", blue = "#076678", purple = "#8f3f71", magenta = "#a0447a", cyan = "#0e6e8c",
    teal = "#2a7d6e", navy = "#2b5a8a", brown = "#8a5a1a" }
    or { orange = "#fe8019", grey = "#a89984", fg = "#ebdbb2", aqua = "#8ec07c", yellow = "#fabd2f", green = "#b8bb26",
      red = "#fb4934", blue = "#83a598", purple = "#d3869b", magenta = "#d386b4", cyan = "#7fd4ff", teal = "#6fc2b0",
      navy = "#7aa7d6", brown = "#d8a657" }
  local fg = light and 237 or 223
  local function t(name, col, cterm, style, style2)
    local spec = { fg = col, ctermfg = cterm, cterm = {} }
    if style then spec[style] = true; spec.cterm[style] = true end
    if style2 then spec[style2] = true; spec.cterm[style2] = true end
    d(name, spec)
  end
  -- the console: text colours only, no background on any line
  t("GcatTitle", C.cyan, 31, "bold")
  t("GcatTurn", C.grey, 246)
  t("GcatAct", C.blue, 24)
  t("GcatOk", C.green, 100)
  t("GcatErr", C.red, 124)
  t("GcatWarn", C.yellow, 136)
  t("GcatSay", C.magenta, 132)
  t("GcatObj", C.orange, 130, "bold")
  t("GcatAsk", C.purple, 96, "bold")
  t("GcatDone", C.green, 100, "bold")
  d("GcatDim", { link = "Comment" })
  t("GcatMove", C.cyan, 31)
  t("GcatUser", C.fg, fg, "bold")
  t("GcatThink", light and "#8a8a7a" or "#7c7a70", 244, "italic")
  t("GcatSteer", C.cyan, 31, "italic")
  -- the panes
  t("GcatSection", C.orange, 130, "bold")
  t("GcatLabel", C.grey, 246, "bold")
  t("GcatName", C.fg, fg, "bold")
  t("GcatMeta", C.teal, 30)
  t("GcatFact", C.brown, 94, "italic")
  t("GcatRepo", C.navy, 25, "bold")
  t("GcatBackup", C.grey, 246)
  t("GcatPlan", C.orange, 130, "bold")
  t("GcatStepCmd", C.fg, fg, "bold")
  t("GcatOp", C.fg, fg)
  t("GcatOpExt", C.cyan, 31)
  t("GcatOpUndo", C.magenta, 132)
  -- branches and refs (git's own colours: HEAD cyan, local green, remote red, tags yellow)
  t("GcatBranchName", C.orange, 130, "bold")
  t("GcatCurBranch", C.orange, 130, "bold")
  t("GcatBranch", C.navy, 25)
  t("GcatMainRef", C.purple, 96, "bold")
  t("GcatHeadRef", C.cyan, 31, "bold")
  t("GcatLocalRef", C.green, 100, "bold")
  t("GcatRemoteRef", C.red, 124)
  t("GcatTagRef", C.yellow, 136, "bold")
  t("GcatAhead", C.green, 100, "bold")
  t("GcatBehind", C.red, 124, "bold")
  t("GcatTrail", C.teal, 30)
  t("GcatFold", C.grey, 246)
  t("GcatGroup", C.purple, 96, "bold")
  t("GcatPR", C.magenta, 132, "bold")
  -- commits and the map
  t("GcatSha", C.yellow, 136)
  t("GcatCommit", C.fg, fg)
  t("GcatGraph", C.blue, 24)
  t("GcatMine", C.green, 100, "bold")
  t("GcatTheirs", C.blue, 24)
  -- files, conflicts
  t("GcatFile", C.aqua, 29)
  t("GcatFileName", C.fg, fg, "bold", "underline")
  t("GcatStaged", C.green, 100)
  t("GcatModified", C.orange, 166)
  t("GcatDeleted", C.red, 124)
  t("GcatUntracked", C.teal, 30)
  t("GcatConflict", C.red, 124, "bold")
  t("GcatInProgress", C.orange, 166, "bold")
  t("GcatOurs", C.green, 100, "bold")
  t("GcatTheirsC", C.blue, 24, "bold")
  -- diffs
  t("GcatDiffHead", C.fg, fg, "bold")
  t("GcatDiffMeta", C.grey, 246)
  t("GcatDiffHunk", C.purple, 96)
  t("GcatDiffAdd", C.green, 100)
  t("GcatDiffDel", C.red, 124)
  -- edge chips: a dark background and a bright text per state (any theme); the value in the same colours inverted
  for name, c in pairs({
    Up = { "#1f3d1f", "#b8f56a", 22, 154 }, Run = { "#102f45", "#7fd4ff", 24, 117 },
    Ask = { "#3d1838", "#f59ad8", 53, 212 }, Warn = { "#4a2a0a", "#ffaf5f", 94, 215 },
    Bad = { "#4a1414", "#ff6b6b", 52, 203 }, Old = { "#303030", "#bcbcbc", 236, 250 },
    Mag = { "#2e1f4d", "#c6a6ff", 54, 183 },
  }) do
    d("GcatEdge" .. name, { bg = c[1], fg = c[2], bold = true, ctermbg = c[3], ctermfg = c[4], cterm = { bold = true } })
    d("GcatEdge" .. name .. "Inv", { bg = c[2], fg = c[1], bold = true, ctermbg = c[4], ctermfg = c[3], cterm = { bold = true } })
  end
end
set_hl()
api.nvim_create_autocmd("ColorScheme", { callback = set_hl })

local function valid_win(w) return w and api.nvim_win_is_valid(w) end
local function valid_buf(b) return b and api.nvim_buf_is_valid(b) end
local function nn(v) return v ~= nil and v ~= vim.NIL end
local function str(v) return nn(v) and tostring(v) or "" end

local function notify(msg, level) vim.notify("gcat: " .. msg, level or vim.log.levels.INFO) end
local function send(msg)
  if S and S.job then fn.chansend(S.job, vim.json.encode(msg) .. "\n") end
end
local function op(name, t)
  t = t or {}
  t.t, t.op = "op", name
  send(t)
end
local function esc(s) return (tostring(s or ""):gsub("%%", "%%%%")) end
local function in_tab() return S ~= nil and S.tab ~= nil and api.nvim_tabpage_is_valid(S.tab) and api.nvim_get_current_tabpage() == S.tab end
local function win_in_tab(w) return valid_win(w) and S.tab ~= nil and api.nvim_win_get_tabpage(w) == S.tab end

--- the current branch (the context): its name, "@<sha>" when detached; nil before the backend says
local function current()
  local b = S and S.state and S.state.branch
  return (nn(b) and b ~= "") and b or nil
end
--- the branch whose console GCAT shows ("" before there is one)
local function shown()
  if not S then return "" end
  return S.sview or current() or ""
end
local function repo_root() return S and S.repo and S.repo.root or nil end

-- ---------------------------------------------------------------- the LLM and IFACE panes
local function scroll_to_end(buf)
  for _, w in ipairs(api.nvim_list_wins()) do
    if api.nvim_win_get_buf(w) == buf and w ~= api.nvim_get_current_win() then
      pcall(api.nvim_win_set_cursor, w, { api.nvim_buf_line_count(buf), 0 })
    end
  end
end

local function append(key, text, hl)
  if not S then return end
  local buf = S.bufs[key]
  if not valid_buf(buf) then return end
  local lines = vim.split(text or "", "\n", { plain = true })
  local at = api.nvim_buf_line_count(buf)
  if at == 1 and api.nvim_buf_get_lines(buf, 0, 1, false)[1] == "" then at = 0 end
  vim.bo[buf].modifiable = true
  api.nvim_buf_set_lines(buf, at, at == 0 and 1 or at, false, lines)
  vim.bo[buf].modifiable = false
  if hl then
    for i = 0, #lines - 1 do pcall(api.nvim_buf_set_extmark, buf, NS, at + i, 0, { line_hl_group = hl, priority = 50 }) end
  end
  scroll_to_end(buf)
end

local function append_raw(key, text, hl)
  local buf = S.bufs[key]
  local n = api.nvim_buf_line_count(buf)
  vim.bo[buf].modifiable = true
  if not (S.raw_row and S.raw_row < n) then
    local empty = n == 1 and api.nvim_buf_get_lines(buf, 0, 1, false)[1] == ""
    if not empty then
      api.nvim_buf_set_lines(buf, n, n, false, { "" })
      n = n + 1
    end
    S.raw_row = n - 1
  end
  local parts = vim.split(text or "", "\n", { plain = true })
  local head = api.nvim_buf_get_lines(buf, S.raw_row, S.raw_row + 1, false)[1] or ""
  local row0, col0 = S.raw_row, #head
  api.nvim_buf_set_text(buf, row0, col0, row0, col0, parts)
  S.raw_row = row0 + #parts - 1
  if hl then
    local end_col = #parts == 1 and col0 + #parts[1] or #parts[#parts]
    local last = S.raw_mark
    if last and last.buf == buf and last.hl == hl and last.erow == row0 and last.ecol == col0 then
      pcall(api.nvim_buf_set_extmark, buf, NS, last.row, last.col, { id = last.id, end_row = S.raw_row, end_col = end_col, hl_group = hl, priority = 60 })
    else
      local ok, id = pcall(api.nvim_buf_set_extmark, buf, NS, row0, col0, { end_row = S.raw_row, end_col = end_col, hl_group = hl, priority = 60 })
      last = ok and { buf = buf, hl = hl, id = id, row = row0, col = col0 } or nil
    end
    if last then last.erow, last.ecol = S.raw_row, end_col end
    S.raw_mark = last
  else
    S.raw_mark = nil
  end
  vim.bo[buf].modifiable = false
  scroll_to_end(buf)
end

-- ---------------------------------------------------------------- GCAT: one console per branch
local function put_lines(buf, ns, at, lines, hls, replace_to)
  api.nvim_buf_set_lines(buf, at, replace_to or at, false, lines)
  for _, h in ipairs(hls or {}) do
    pcall(api.nvim_buf_set_extmark, buf, ns, at + h[1], h[2], { end_col = h[3], hl_group = h[4], priority = 60 })
  end
end

local function chat_end(buf) return api.nvim_buf_line_count(buf) - 1 end -- before the prompt line

local function chat_render(c, msg)
  local buf = S.chats[c]
  if not valid_buf(buf) then return end
  local lines, hls = {}, {}
  for i, ln in ipairs(vim.split(tostring(msg.text or ""), "\n", { plain = true })) do
    lines[i] = ln
    if nn(msg.hl) and #ln > 0 then hls[#hls + 1] = { i - 1, 0, #ln, msg.hl } end
  end
  put_lines(buf, NS, chat_end(buf), lines, hls)
  scroll_to_end(buf)
end

local function on_hist(msg)
  local c = str(msg.c)
  local buf, cs = S.chats[c], S.cs[c]
  if not (valid_buf(buf) and cs and cs.loading) then return end
  put_lines(buf, NS, 0, msg.lines or {}, msg.hls or {})
  cs.loading = false
  local queued = cs.queue
  cs.queue = {}
  for _, q in ipairs(queued) do
    if not nn(q.seq) or q.seq > (msg.upto or 0) then chat_render(c, q) end
  end
  for _, w in ipairs(api.nvim_list_wins()) do
    if api.nvim_win_get_buf(w) == buf then pcall(api.nvim_win_set_cursor, w, { api.nvim_buf_line_count(buf), 0 }) end
  end
end

local chat_buf -- (below: it needs the keys)
local refresh_bars, set_view, layout, show_ctx -- (below)

--- a console line: to its branch's console (msg.c; none: the console GCAT shows now)
local function route(msg)
  local c = nn(msg.c) and tostring(msg.c) or shown()
  if not valid_buf(S.chats[c]) then
    if c ~= shown() then return end -- not opened: its history comes when it is
    chat_buf(c)
  end
  local cs = S.cs[c]
  if cs.loading then cs.queue[#cs.queue + 1] = msg; return end
  chat_render(c, msg)
end

local function chat_note(text, hl)
  if not S then return end
  route({ t = "w", text = text, hl = hl })
end

-- ---------------------------------------------------------------- headers
local function net_state()
  local net = S and S.state and S.state.net
  return type(net) == "table" and net or {}
end
local function joined() return net_state().joined == true end

local function power_text()
  local l = S and S.state and S.state.llm
  if type(l) ~= "table" then return "⚡ …" end
  return (l.up and "⚡ :" or "⚡ off :") .. tostring(l.port)
end

local function kchars(n)
  n = tonumber(n) or 0
  return n >= 1000 and string.format("%.1fk", n / 1000) or tostring(n)
end

local function short(s, n)
  s = tostring(s or "")
  if fn.strchars(s) <= n then return s end
  return fn.strcharpart(s, 0, n - 1) .. "…"
end

local function fit(s, width)
  if fn.strdisplaywidth(s) <= width then return s end
  local n = fn.strchars(s)
  while n > 0 and fn.strdisplaywidth(fn.strcharpart(s, 0, n)) > width - 1 do n = n - 1 end
  return fn.strcharpart(s, 0, n) .. "…"
end

local function bar(color, badge, text, w)
  local room = api.nvim_win_get_width(w) - fn.strdisplaywidth(badge) - 3
  return "%#Gcat" .. color .. "Badge# " .. esc(badge) .. " %#Gcat" .. color .. "Bar# " .. esc(fit(text, math.max(1, room)))
end

--- a header of chips: the badge, then {text, "Mid"|"Dark"|"Bar", stretch?} (a stretching chip is cut to fit)
local function chips(color, badge, parts, w)
  local head = " " .. badge .. " "
  local fixed = fn.strdisplaywidth(head)
  for _, p in ipairs(parts) do
    if p[1] ~= "" and not p[3] then fixed = fixed + fn.strdisplaywidth(" " .. p[1] .. " ") end
  end
  local out, last = { "%#Gcat" .. color .. "Badge#" .. esc(head) }, "Badge"
  for _, p in ipairs(parts) do
    if p[1] ~= "" then
      local text = p[3] and fit(p[1], math.max(1, api.nvim_win_get_width(w) - fixed - 2)) or p[1]
      out[#out + 1] = "%#Gcat" .. color .. p[2] .. "# " .. esc(text) .. " "
      last = p[2]
    end
  end
  if last ~= "Bar" then out[#out + 1] = "%#Gcat" .. color .. "Bar#" end
  return table.concat(out)
end

local function main_chips()
  local st = S and S.state or {}
  local cy = nn(st.cyc) and st.cyc or nil
  local rest, mid = {}, nil
  local work = cy and ("● request " .. str(cy.k) .. " · turn " .. str(cy.turn) .. "/" .. str(cy.turns)
    .. ((nn(cy.act) and cy.act ~= "") and (" · " .. cy.act) or "")) or nil
  local v = S and S.sview
  if v and v ~= current() then
    mid = "◇ " .. v .. " · its console (typing goes to " .. (current() or "?") .. ")"
    if nn(st.pending) then rest[#rest + 1] = "❓ waits for you" elseif work then rest[#rest + 1] = work end
  elseif nn(st.pending) then
    mid = st.pending.kind == "approve" and "❓ y / n / a" or "❓ answer"
  elseif nn(st.plan_wait) and st.plan_wait then
    mid = "❓ p" .. str(st.plan_wait) .. ": y runs it all · s one step · n drops it"
  elseif st.awaiting == "token" then
    mid = "🔑 the GitHub token"
  elseif work then
    mid = work
  elseif st.busy then
    mid = "● working"
  else
    mid = S and S.job and ("⎇ " .. (current() or "no repository") .. " · idle") or "✖ stopped"
  end
  if cy and nn(cy.streaming) and cy.streaming ~= "" then
    rest[#rest + 1] = (cy.streaming == "think" and "💭 " or "✍ ") .. kchars(cy.chars)
  end
  if nn(st.ops_busy) and st.ops_busy ~= "" then rest[#rest + 1] = "⟳ " .. short(st.ops_busy, 40) end
  if nn(st.pbusy) and st.pbusy ~= "" and st.pbusy ~= false then rest[#rest + 1] = "▶ " .. tostring(st.pbusy) end
  local ip = type(st.in_progress) == "table" and st.in_progress or {}
  if nn(ip.op) then rest[#rest + 1] = "⚠ " .. tostring(ip.op):upper() .. " in progress" end
  if (tonumber(st.conflicts) or 0) > 0 then rest[#rest + 1] = "⚔ " .. st.conflicts .. " conflicted" end
  if st.auto_yes then rest[#rest + 1] = "AUTO-YES" end
  if not joined() then rest[#rest + 1] = "🌐 off" end
  return { { mid, "Mid" }, { power_text(), "Dark" }, { table.concat(rest, " · "), "Bar", true } }
end

local function llm_chips()
  local st = S and S.state or {}
  local l = type(st.llm) == "table" and st.llm or {}
  if not l.up then return { { "no LLM answers on :" .. tostring(l.port or "?") .. " (!git, panes and === commands work)", "Mid", true } } end
  return {
    { fn.fnamemodify(tostring(l.model or "?"), ":t"), "Mid", true },
    { power_text(), "Dark" },
    { st.think and "💭 thinking" or "", "Bar" },
  }
end

local function net_status()
  local net = net_state()
  return "🌐 @" .. tostring(net.name) .. " " .. (net.connected and ("on " .. tostring(net.network)) or "connecting")
    .. " [" .. tostring(net.state) .. "]" .. ((net.members and net.connected) and (" · " .. net.members .. " members") or "")
end

local CHIPS = { chat = main_chips, log = llm_chips }

refresh_bars = function()
  if not S then return end
  for _, key in ipairs(BOTTOM) do
    local w = S.wins[key]
    if valid_win(w) then
      vim.wo[w].winbar = CHIPS[key] and chips(COLOR[key], BADGE[key], CHIPS[key](), w) or bar(COLOR[key], BADGE[key], net_status(), w)
    end
  end
  local st = S.state or {}
  local ip = type(st.in_progress) == "table" and st.in_progress or {}
  local w = S.wins.status
  if valid_win(w) then
    local name = S.repo and S.repo.name or "no repository"
    local nconf = tonumber(st.conflicts) or 0
    vim.wo[w].winbar = chips("Status", "STATUS", {
      { name .. (current() and ("  ⎇ " .. current()) or ""), "Mid", true },
      { nn(ip.op) and ("⚠ " .. tostring(ip.op):upper()) or "", "Dark" },
      { nconf > 0 and ("⚔ " .. nconf) or "", "Dark" },
      { st.backup and "⛃" or "", "Dark" },
    }, w)
  end
  w = S.wins.map
  if valid_win(w) then
    local m = S.docs.map or {}
    local depth = tonumber(m.depth) or 1
    vim.wo[w].winbar = chips("Map", "MAP", {
      { str(m.title) ~= "" and str(m.title) or "where things are", "Mid", true },
      { str(m.kind) ~= "" and (str(m.kind) .. (depth > 1 and ("  ‹" .. (depth - 1) .. " <BS>") or "")) or "", "Dark" },
    }, w)
  end
  w = S.wins.plan
  if valid_win(w) then
    if S.plan_editing then
      vim.wo[w].winbar = chips("Plan", "PLAN EDIT", {
        { "p" .. tostring(S.plan_editing) .. ": one step per line — git <args>  # why", "Mid", true },
        { ":w / <C-s> saves · q cancels", "Dark" },
      }, w)
    else
      local p = S.docs.plan or {}
      local sp = nn(st.plan) and st.plan or {}
      local prog = (nn(sp.n) and sp.n == p.n) and (tostring(sp.done) .. "/" .. tostring(sp.steps)) or ""
      vim.wo[w].winbar = chips("Plan", "PLAN", {
        { nn(p.n) and ("p" .. tostring(p.n) .. " " .. str(p.title)) or "no plan", "Mid", true },
        { nn(p.status) and (tostring(p.status):upper() .. (prog ~= "" and (" " .. prog) or "")) or "", "Dark" },
      }, w)
    end
  end
  w = S.wins.branches
  if valid_win(w) then
    local b = S.docs.branches or {}
    local f = str(b.filter)
    vim.wo[w].winbar = chips("Branch", "BRANCHES", {
      { f ~= "" and ("/ " .. f) or ("⎇ " .. (current() or "?")), "Mid", true },
      { nn(b.total) and tostring(b.total) or "", "Dark" },
    }, w)
  end
  w = S.wins.github
  if valid_win(w) then
    local g = type(st.gh) == "table" and st.gh or {}
    vim.wo[w].winbar = chips("Gh", "GITHUB", {
      { nn(g.slug) and tostring(g.slug) or "no GitHub remote", "Mid", true },
      { nn(g.login) and ("@" .. tostring(g.login)) or (not nn(g.slug) and "" or str(g.error) ~= "" and "✘ no credential (T)" or "…"), "Dark" },
    }, w)
  end
  w = S.wins.commit
  if valid_win(w) then
    vim.wo[w].winbar = chips("Commit", S.commit_amend and "AMEND" or "COMMIT", {
      { "on " .. (current() or "?") .. (S.commit_amend and " · replaces the last commit" or " · the staged changes"), "Mid", true },
      { ":w / <C-s> commits · gc drafts · q closes", "Dark" },
    }, w)
  end
end

-- ---------------------------------------------------------------- the input
local function prompt_hl(buf)
  local st = S and S.state or {}
  local c = S and S.chatn[buf] or ""
  local cur = current() or ""
  local live = c == "" or c == cur
  if not live then return "GcatPromptOld" end
  if nn(st.pending) or (nn(st.plan_wait) and st.plan_wait) or st.awaiting == "token" then return "GcatPromptAsk" end
  return "GcatPrompt"
end

api.nvim_set_decoration_provider(NS_PROMPT, {
  on_win = function(_, _, buf) return S ~= nil and S.chatn ~= nil and S.chatn[buf] ~= nil end,
  on_line = function(_, _, buf, row)
    if row ~= api.nvim_buf_line_count(buf) - 1 then return end
    local line = api.nvim_buf_get_lines(buf, row, row + 1, false)[1] or ""
    if line:sub(1, #PROMPT) == PROMPT then
      api.nvim_buf_set_extmark(buf, NS_PROMPT, row, 0, { end_col = #PROMPT_CHIP, hl_group = prompt_hl(buf), ephemeral = true, priority = 200 })
    end
  end,
})

local function submit(text, c)
  text = vim.trim(text or "")
  if text == "" then return end
  if not (S and S.job) then return notify("not running (:Gcat)", WARN) end
  if c and c ~= "" and current() and c ~= current() then
    set_view(nil) -- typed under another branch's console: the line goes to the current branch, shown again
  end
  send({ t = "input", text = text, c = current() })
end

local function interrupt() send({ t = "cancel" }) end

-- ---------------------------------------------------------------- layout
local function pane_opts(w, wrap)
  vim.wo[w].wrap = wrap
  vim.wo[w].number, vim.wo[w].relativenumber, vim.wo[w].list = false, false, false
  vim.wo[w].signcolumn, vim.wo[w].foldcolumn = "no", "0"
  vim.wo[w].cursorline = false
  vim.wo[w].spell = false
end

local function chat_opts(w)
  pane_opts(w, true)
  vim.wo[w].breakindent, vim.wo[w].breakindentopt = true, "shift:2"
  vim.wo[w].winhighlight = "WinBar:GcatMainBar,WinBarNC:GcatMainBar"
end

local function frac(v, default, whole)
  local x = tonumber(v) or default
  return x < 1 and math.floor(whole * x) or math.floor(x)
end

local function sizes()
  if not (S and in_tab()) then return end
  local avail = vim.o.lines - vim.o.cmdheight - 1
  local h = math.max(6, math.min(frac(vim.g.gcat_bottom_height, 0.3, avail), avail - 12))
  local cols = vim.o.columns
  for _, key in ipairs(BOTTOM) do
    local w = S.wins[key]
    if valid_win(w) then vim.wo[w].winfixheight = false; pcall(api.nvim_win_set_height, w, h); vim.wo[w].winfixheight = true end
  end
  if valid_win(S.wins.log) then pcall(api.nvim_win_set_width, S.wins.log, frac(vim.g.gcat_llm_width, 0.32, cols)) end
  if valid_win(S.wins.iface) then pcall(api.nvim_win_set_width, S.wins.iface, frac(vim.g.gcat_iface_width, 0.24, cols)) end
  for key, spec in pairs({ status = { vim.g.gcat_status_width, 0.3 }, branches = { vim.g.gcat_branches_width, 0.27 } }) do
    local w = S.wins[key]
    if valid_win(w) then
      vim.wo[w].winfixwidth = false
      pcall(api.nvim_win_set_width, w, frac(spec[1], spec[2], cols))
      vim.wo[w].winfixwidth = true
    end
  end
  local top = avail - h - 1
  if valid_win(S.wins.github) then
    vim.wo[S.wins.github].winfixheight = false
    pcall(api.nvim_win_set_height, S.wins.github, math.max(4, frac(vim.g.gcat_github_height, 0.42, top)))
    vim.wo[S.wins.github].winfixheight = true
  end
  if valid_win(S.wins.commit) then
    vim.wo[S.wins.commit].winfixheight = false
    pcall(api.nvim_win_set_height, S.wins.commit, math.max(4, frac(vim.g.gcat_commit_height, 9, top)))
    vim.wo[S.wins.commit].winfixheight = true
  end
  if valid_win(S.wins.plan) then
    local n = S.plan_editing and math.max(8, api.nvim_buf_line_count(S.bufs.planedit) + 2)
      or (valid_buf(S.bufs.plan) and api.nvim_buf_line_count(S.bufs.plan) or 6)
    local want = vim.g.gcat_plan_height and frac(vim.g.gcat_plan_height, 0.45, top) or math.min(n + 1, math.floor(top * 0.45))
    vim.wo[S.wins.plan].winfixheight = false
    pcall(api.nvim_win_set_height, S.wins.plan, math.max(5, want))
    vim.wo[S.wins.plan].winfixheight = true
  end
end

--- GCAT's window shows the console of shown()
show_ctx = function()
  if not S then return end
  local buf = chat_buf(shown())
  local w = S.wins.chat
  if valid_win(w) and api.nvim_win_get_buf(w) ~= buf then
    local insert = api.nvim_get_current_win() == w and fn.mode() == "i"
    api.nvim_win_set_buf(w, buf)
    chat_opts(w)
    pcall(api.nvim_win_set_cursor, w, { api.nvim_buf_line_count(buf), 0 })
    if insert then vim.cmd("startinsert!") end
  end
end

local function close_win(key, fallback)
  local w = S.wins[key]
  if not w then return end
  if api.nvim_get_current_win() == w and valid_win(S.wins[fallback]) then api.nvim_set_current_win(S.wins[fallback]) end
  pcall(api.nvim_win_close, w, true)
  S.wins[key] = nil
end

layout = function()
  if not S then return end
  if not (S.tab and api.nvim_tabpage_is_valid(S.tab)) then
    vim.cmd("tabnew")
    S.tab = api.nvim_get_current_tabpage()
    local scratch = api.nvim_get_current_buf()
    local w = api.nvim_get_current_win()
    api.nvim_win_set_buf(w, S.bufs.map)
    if api.nvim_buf_get_name(scratch) == "" and scratch ~= S.bufs.map then pcall(api.nvim_buf_delete, scratch, { force = true }) end
    S.wins = { map = w }
  end
  if not in_tab() then return end
  local W = S.wins
  for _, key in ipairs(ORDER) do
    if W[key] and not win_in_tab(W[key]) then W[key] = nil end
  end
  if not W.map then W.map = api.nvim_open_win(S.bufs.map, false, { split = "above", win = -1 }) end
  if not W.chat then
    local buf = chat_buf(shown())
    W.chat = api.nvim_open_win(buf, false, { split = "below", win = -1 })
    pcall(api.nvim_win_set_cursor, W.chat, { api.nvim_buf_line_count(buf), 0 })
  end
  if not W.log then
    W.log = api.nvim_open_win(S.bufs.log, false, { split = "right", win = W.chat })
    pcall(api.nvim_win_set_cursor, W.log, { api.nvim_buf_line_count(S.bufs.log), 0 })
  end
  if joined() and not W.iface then
    W.iface = api.nvim_open_win(S.bufs.iface, false, { split = "right", win = W.log })
  elseif not joined() and W.iface then
    close_win("iface", "chat")
  end
  if not W.status then W.status = api.nvim_open_win(S.bufs.status, false, { split = "left", win = W.map }) end
  if not W.branches then W.branches = api.nvim_open_win(S.bufs.branches, false, { split = "right", win = W.map }) end
  if not W.github then W.github = api.nvim_open_win(S.bufs.github, false, { split = "below", win = W.branches }) end
  if S.plan_open and not W.plan then
    W.plan = api.nvim_open_win(S.bufs.plan, false, { split = "below", win = W.map })
  elseif not S.plan_open and W.plan then
    S.plan_editing = nil
    close_win("plan", "map")
  end
  if valid_win(W.plan) then
    local want = S.plan_editing and S.bufs.planedit or S.bufs.plan
    if api.nvim_win_get_buf(W.plan) ~= want then api.nvim_win_set_buf(W.plan, want) end
  end
  if S.commit_open and not W.commit then
    W.commit = api.nvim_open_win(S.bufs.commit, false, { split = "below", win = W.status })
  elseif not S.commit_open and W.commit then
    close_win("commit", "status")
  end
  chat_opts(W.chat)
  for _, key in ipairs({ "log", "iface" }) do
    local w = W[key]
    if valid_win(w) then
      pane_opts(w, true)
      vim.wo[w].winhighlight = ("WinBar:Gcat%s,WinBarNC:Gcat%s"):gsub("%%s", COLOR[key] .. "Bar")
    end
  end
  for key, color in pairs({ status = "Status", map = "Map", plan = "Plan", branches = "Branch", github = "Gh" }) do
    local w = W[key]
    if valid_win(w) then
      pane_opts(w, key == "plan" or key == "github")
      vim.wo[w].linebreak, vim.wo[w].breakindent = true, true
      vim.wo[w].cursorline = true
      vim.wo[w].sidescrolloff = 4
      vim.wo[w].winhighlight = ("WinBar:Gcat%sBar,WinBarNC:Gcat%sBar"):format(color, color)
    end
  end
  if valid_win(W.plan) and S.plan_editing then
    vim.wo[W.plan].number, vim.wo[W.plan].wrap, vim.wo[W.plan].cursorline = true, false, true
  end
  if valid_win(W.commit) then
    pane_opts(W.commit, true)
    vim.wo[W.commit].number = true
    vim.wo[W.commit].colorcolumn = "73"
    vim.wo[W.commit].winhighlight = "WinBar:GcatCommitBar,WinBarNC:GcatCommitBar"
  end
  show_ctx()
  sizes()
  refresh_bars()
end

local function refresh()
  if not S then return end
  if in_tab() then layout() else refresh_bars() end
end

-- ---------------------------------------------------------------- documents
local function set_doc(buf, lines, hls, rows)
  vim.bo[buf].modifiable = true
  api.nvim_buf_set_lines(buf, 0, -1, false, lines or {})
  vim.bo[buf].modifiable = false
  api.nvim_buf_clear_namespace(buf, NS_DOC, 0, -1)
  for _, h in ipairs(hls or {}) do
    pcall(api.nvim_buf_set_extmark, buf, NS_DOC, h[1], h[2], { end_col = h[3], hl_group = h[4], priority = 70 })
  end
  for row, r in pairs(type(rows) == "table" and rows or {}) do
    if type(r) == "table" and nn(r.chips) and #r.chips > 0 then
      local vt = {}
      for _, c in ipairs(r.chips) do
        local edge = "GcatEdge" .. tostring(nn(c[3]) and c[3] or "Old")
        vt[#vt + 1] = { " " .. str(c[1]) .. " ", edge }
        if str(c[2]) ~= "" then vt[#vt + 1] = { " " .. str(c[2]) .. " ", edge .. "Inv" } end
      end
      pcall(api.nvim_buf_set_extmark, buf, NS_DOC, tonumber(row), 0, { virt_text = vt, virt_text_pos = "right_align", priority = 80 })
    end
  end
end

local function row_of(key)
  local w = S and S.wins[key]
  if not valid_win(w) then return nil end
  local doc = S.docs[key]
  local rows = doc and doc.rows
  if type(rows) ~= "table" then return nil end
  local r = rows[tostring(api.nvim_win_get_cursor(w)[1] - 1)]
  return type(r) == "table" and r or nil
end

-- ---------------------------------------------------------------- floats, files, urls
local function float(title, text, ft)
  local lines = vim.split(tostring(text or ""), "\n", { plain = true })
  local width = 20
  for _, l in ipairs(lines) do width = math.max(width, fn.strdisplaywidth(l)) end
  width = math.min(width + 2, math.floor(vim.o.columns * 0.8))
  local height = math.min(#lines, math.floor(vim.o.lines * 0.7))
  local b = api.nvim_create_buf(false, true)
  api.nvim_buf_set_lines(b, 0, -1, false, lines)
  vim.bo[b].bufhidden, vim.bo[b].modifiable = "wipe", false
  if ft and ft ~= "" then vim.bo[b].filetype = ft end
  local w = api.nvim_open_win(b, true, { relative = "editor", row = math.floor((vim.o.lines - height) / 2) - 1,
    col = math.floor((vim.o.columns - width) / 2), width = width, height = math.max(1, height), style = "minimal",
    border = "rounded", title = " " .. short(title, width - 4) .. " ", title_pos = "left" })
  vim.wo[w].wrap = true
  for _, k in ipairs({ "q", "<Esc>", "K", "<CR>" }) do
    vim.keymap.set("n", k, function() pcall(api.nvim_win_close, w, true) end, { buffer = b, silent = true, nowait = true })
  end
end

--- a file of the repository in the tab you came from (a new tab when there is none)
local function open_file(path, line)
  path = tostring(path or "")
  if path == "" then return notify("no file", WARN) end
  if fn.filereadable(path) == 0 and fn.isdirectory(path) == 0 then return notify("not in the work tree: " .. path, WARN) end
  if not M.back() then vim.cmd("tabnew") end
  vim.cmd("edit " .. ((tonumber(line) or 0) > 1 and ("+" .. tonumber(line) .. " ") or "") .. fn.fnameescape(path))
end

local function open_url(url)
  url = str(url)
  if url == "" then return notify("no link on this line", WARN) end
  if vim.ui.open then
    local ok, err = pcall(vim.ui.open, url)
    if ok then return notify("opened " .. url) end
    return notify("cannot open " .. url .. ": " .. tostring(err), WARN)
  end
  fn.setreg("+", url)
  notify("copied " .. url)
end

local function confirm(q) return fn.confirm(q, "&Yes\n&No", 2) == 1 end
local function input(prompt, default, cb)
  vim.ui.input({ prompt = prompt, default = default }, function(v)
    if v ~= nil then cb(vim.trim(v)) end
  end)
end

-- ---------------------------------------------------------------- the COMMIT editor (on demand, under STATUS)
local function git_out(args)
  local root = repo_root()
  if not root then return {} end
  local cmd = { "git", "-C", root }
  vim.list_extend(cmd, args)
  local out = fn.systemlist(cmd)
  return vim.v.shell_error == 0 and out or {}
end

function M.commit(amend, text)
  if not (S and S.job) then return notify("not running (:Gcat)", WARN) end
  if not repo_root() then return notify("no repository", WARN) end
  local b = S.bufs.commit
  local head = git_out({ "rev-parse", "-q", "--verify", "HEAD" })[1] or ""
  local body = {}
  for _, l in ipairs(api.nvim_buf_get_lines(b, 0, -1, false)) do
    if not l:match("^#") then body[#body + 1] = l end
  end
  local kept = vim.trim(table.concat(body, "\n"))
  local lines
  if text and vim.trim(text) ~= "" then
    lines = vim.split(vim.trim(text), "\n", { plain = true })
  elseif amend then
    lines = git_out({ "log", "-1", "--format=%B" })
    while #lines > 0 and vim.trim(lines[#lines]) == "" do table.remove(lines) end
    if #lines == 0 then lines = { "" } end
  elseif kept ~= "" and S.commit_head == head and not S.commit_amend then
    lines = vim.split(kept, "\n", { plain = true }) -- not committed yet: the text you wrote stays
  else
    lines = { "" }
  end
  local staged = #git_out({ "diff", "--cached", "--name-only" })
  lines[#lines + 1] = ""
  lines[#lines + 1] = "# " .. (amend and "amend the last commit" or "commit") .. " on " .. (current() or "?") .. " · "
    .. staged .. " staged file" .. (staged == 1 and "" or "s") .. (staged == 0 and not amend and " (s in STATUS stages)" or "")
  lines[#lines + 1] = "# :w or <C-s> commits · gc drafts a message from the staged diff · q closes (the text stays)"
  lines[#lines + 1] = "# lines starting with # are left out"
  api.nvim_buf_set_lines(b, 0, -1, false, lines)
  vim.bo[b].modified = false
  S.commit_open, S.commit_amend, S.commit_head = true, amend and true or false, head
  if not in_tab() then M.show() end
  layout()
  if valid_win(S.wins.commit) then
    api.nvim_set_current_win(S.wins.commit)
    pcall(api.nvim_win_set_cursor, S.wins.commit, { 1, 0 })
    vim.cmd("stopinsert")
  end
end

local function commit_send()
  local b = S.bufs.commit
  local body = {}
  for _, l in ipairs(api.nvim_buf_get_lines(b, 0, -1, false)) do
    if not l:match("^#") then body[#body + 1] = l end
  end
  local msg = vim.trim(table.concat(body, "\n"))
  if msg == "" and not S.commit_amend then return notify("an empty message: not committed", WARN) end
  op("commit", { message = msg, amend = S.commit_amend })
  vim.bo[b].modified = false
  vim.cmd("stopinsert")
  S.commit_open = false
  layout()
  if valid_win(S.wins.status) then api.nvim_set_current_win(S.wins.status) end
end

local function commit_close()
  vim.bo[S.bufs.commit].modified = false
  S.commit_open = false
  layout()
  if valid_win(S.wins.status) then api.nvim_set_current_win(S.wins.status) end
end

-- ---------------------------------------------------------------- the PLAN pane (opens with a plan) and its editor
function M.plan(toggle)
  if not S then return end
  if toggle and S.plan_open and in_tab() and valid_win(S.wins.plan) then
    S.plan_open, S.plan_closed = false, (S.state.plan and S.state.plan.n) or true
    layout()
    return
  end
  S.plan_open, S.plan_closed = true, nil
  if not in_tab() then M.show() end
  layout()
  if valid_win(S.wins.plan) then api.nvim_set_current_win(S.wins.plan); vim.cmd("stopinsert") end
end

local function plan_n()
  local p = S and S.docs.plan
  return p and nn(p.n) and p.n or nil
end

local function plan_act(act, extra)
  local n = plan_n()
  if not n then return notify("no plan", WARN) end
  local msg = extra or {}
  msg.act, msg.n = act, n
  op("plan", msg)
end

local function plan_edit()
  local p = S.docs.plan or {}
  if not nn(p.n) then return notify("no plan to edit", WARN) end
  if p.status ~= "proposed" and p.status ~= "paused" and p.status ~= "failed" then
    return notify("p" .. p.n .. " is " .. str(p.status) .. ": only a proposed, paused or failed plan is edited", WARN)
  end
  local lines = {
    "# p" .. p.n .. " " .. str(p.title),
    "# the steps still to run, one per line:  git <args>  # why     (gh <args> too; another command: a step you do)",
    "# delete a line to drop its step, add lines for new ones · :w or <C-s> saves (gcat checks it again) · q cancels",
  }
  for _, s in ipairs(type(p.steps) == "table" and p.steps or {}) do
    if s.status ~= "done" and s.status ~= "skipped" then
      lines[#lines + 1] = str(s.cmd) .. (str(s.why) ~= "" and ("  # " .. str(s.why)) or "")
    end
  end
  local b = S.bufs.planedit
  api.nvim_buf_set_lines(b, 0, -1, false, lines)
  vim.bo[b].modified = false
  S.plan_editing, S.plan_open = p.n, true
  layout()
  if valid_win(S.wins.plan) then
    api.nvim_set_current_win(S.wins.plan)
    pcall(api.nvim_win_set_cursor, S.wins.plan, { math.min(4, api.nvim_buf_line_count(b)), 0 })
  end
end

local function plan_save()
  local n = S.plan_editing
  if not n then return end
  local steps = {}
  for _, l in ipairs(api.nvim_buf_get_lines(S.bufs.planedit, 0, -1, false)) do
    if vim.trim(l) ~= "" and not l:match("^%s*#") then steps[#steps + 1] = l end
  end
  op("plan", { act = "edit", n = n, steps = steps })
  vim.bo[S.bufs.planedit].modified = false
  vim.cmd("stopinsert")
  S.plan_editing = nil
  layout()
  if valid_win(S.wins.plan) then api.nvim_set_current_win(S.wins.plan) end
end

local function plan_cancel()
  vim.bo[S.bufs.planedit].modified = false
  vim.cmd("stopinsert")
  S.plan_editing = nil
  layout()
end

-- ---------------------------------------------------------------- navigation
function M.focus(key)
  if not (S and S.wins) then return end
  local w = S.wins[key]
  if not valid_win(w) then w, key = S.wins.chat, "chat" end
  if not valid_win(w) then return end
  api.nvim_set_current_win(w)
  if key == "chat" then
    pcall(api.nvim_win_set_cursor, w, { api.nvim_buf_line_count(api.nvim_win_get_buf(w)), 0 })
    vim.cmd("startinsert!")
  else
    vim.cmd("stopinsert")
  end
end

local function cycle(delta)
  if not (S and in_tab()) then return end
  local list = {}
  for _, k in ipairs(ORDER) do if valid_win(S.wins[k]) then list[#list + 1] = k end end
  if #list == 0 then return end
  local i = 1
  for n, k in ipairs(list) do if S.wins[k] == api.nvim_get_current_win() then i = n end end
  M.focus(list[(i - 1 + delta) % #list + 1])
end

local function set_visible(on)
  if S and S.job and S.visible ~= on then
    S.visible = on
    op("visible", { on = on })
  end
end

function M.show()
  if not S then return M.start() end
  if not in_tab() then
    S.prev_tab = api.nvim_get_current_tabpage()
    S.anchor = api.nvim_get_current_win()
  end
  if S.tab and api.nvim_tabpage_is_valid(S.tab) then api.nvim_set_current_tabpage(S.tab) end
  layout()
  set_visible(true)
  M.focus("status")
end

function M.back()
  if S and S.prev_tab and api.nvim_tabpage_is_valid(S.prev_tab) and S.prev_tab ~= S.tab then
    vim.cmd("stopinsert")
    api.nvim_set_current_tabpage(S.prev_tab)
    if valid_win(S.anchor) and api.nvim_win_get_tabpage(S.anchor) == S.prev_tab then pcall(api.nvim_set_current_win, S.anchor) end
    return true
  end
  return false
end

function M.toggle()
  if not S then return M.start() end
  if in_tab() then return M.back() end
  M.show()
end

-- ---------------------------------------------------------------- which branch's console GCAT shows
set_view = function(c)
  if not S then return end
  if c == current() or c == "" then c = nil end
  S.sview = c
  if S.view_sent ~= (c or "") then
    S.view_sent = c or ""
    op("view", { c = c })
  end
  show_ctx()
  refresh_bars()
end

-- ---------------------------------------------------------------- backend messages
local function on_doc(key, msg)
  local buf = S.bufs[key]
  if not valid_buf(buf) then return end
  local w = S.wins[key]
  local showing = valid_win(w) and api.nvim_win_get_buf(w) == buf
  local keep = showing and api.nvim_win_get_cursor(w) or nil
  local old = S.docs[key]
  S.docs[key] = msg
  set_doc(buf, msg.lines, msg.hls, msg.rows)
  if key == "map" and (not old or old.kind ~= msg.kind or old.title ~= msg.title or old.depth ~= msg.depth) then
    keep = showing and { 1, 0 } or nil -- something else on the map: from its top
  end
  if keep then pcall(api.nvim_win_set_cursor, w, { math.min(keep[1], api.nvim_buf_line_count(buf)), keep[2] }) end
  if key == "plan" and in_tab() then sizes() end
  refresh_bars()
end

local function on_state(msg)
  local was_joined = joined()
  local old = S.state or {}
  local old_plan = (type(old.plan) == "table") and old.plan.n or nil
  S.state = msg
  local cur = current()
  local again = joined() ~= was_joined
  if cur ~= S.last_cur then -- a switch: the console follows the new current branch
    S.last_cur = cur
    if S.sview == cur then S.sview = nil end
    show_ctx()
  end
  local p = type(msg.plan) == "table" and msg.plan or nil
  if p and p.n ~= old_plan and S.plan_closed ~= p.n then -- a plan to follow: PLAN opens
    if not S.plan_open then S.plan_open, again = true, true end
  end
  if again then refresh() else refresh_bars() end
end

local function on_repo(msg)
  local same = S.repo and S.repo.key == msg.key
  S.repo = { key = msg.key, name = msg.name, root = msg.root }
  if same then return end
  -- another repository: its consoles start again (they load from its memory)
  local old = S.chats
  S.chats, S.chatn, S.cs, S.sview, S.view_sent, S.last_cur = {}, {}, {}, nil, nil, nil
  S.docs = {}
  if valid_win(S.wins.chat) then api.nvim_win_set_buf(S.wins.chat, chat_buf(shown())) end
  for _, b in pairs(old or {}) do if valid_buf(b) then pcall(api.nvim_buf_delete, b, { force = true }) end end
  refresh_bars()
end

local function on_message(msg)
  local t = msg.t
  if t == "w" then
    if msg.b == "log" or msg.b == "iface" then
      if msg.raw then
        append_raw(msg.b, msg.text, nn(msg.hl) and msg.hl or nil)
      else
        if msg.eos then S.raw_row = nil end
        if not msg.eos or (msg.text or "") ~= "" then append(msg.b, msg.text, nn(msg.hl) and msg.hl or nil) end
      end
    else
      route(msg)
    end
  elseif t == "hist" then
    on_hist(msg)
  elseif t == "state" then
    on_state(msg)
  elseif t == "status" or t == "map" or t == "plan" or t == "branches" or t == "github" then
    on_doc(t, msg)
  elseif t == "repo" then
    on_repo(msg)
  elseif t == "focus" then
    if msg.pane == "plan" and msg.show and not S.plan_open then
      S.plan_open, S.plan_closed = true, nil
      refresh()
    end
    if not in_tab() and msg.pane == "plan" then notify("a plan to review (gcatk: the PLAN pane)", WARN) end
  elseif t == "info" then
    float(str(msg.title), str(msg.text), str(msg.ft))
  elseif t == "open" then
    open_file(msg.path, msg.line)
  elseif t == "commit_draft" then
    M.commit(false, str(msg.text))
  elseif t == "secret" then
    vim.schedule(function()
      local ok, tok = pcall(fn.inputsecret, str(msg.prompt) ~= "" and str(msg.prompt) or "secret: ")
      op("gh_token", { token = ok and tok or "" })
    end)
  elseif t == "ask" then
    local what = (msg.kind == "approve" and "approve " or "asks: ") .. str(msg.text)
    if in_tab() then
      set_view(nil)
      local cw = api.nvim_get_current_win()
      if cw ~= S.wins.chat and cw ~= S.wins.commit and not (S.plan_editing and cw == S.wins.plan) then M.focus("chat") end
    else
      notify(what .. "  (gcatk: answer in its tab, or :GcatAsk <answer>)", WARN)
    end
  elseif t == "alert" then
    if not in_tab() then notify(str(msg.text), WARN) end
  elseif t == "exit" then
    chat_note("backend exited", "Comment")
  end
end

local function on_stdout(_, data)
  if not S then return end
  data[1] = (S.partial or "") .. data[1]
  S.partial = table.remove(data)
  for _, line in ipairs(data) do
    if line ~= "" then
      local ok, msg = pcall(vim.json.decode, line)
      if ok and type(msg) == "table" then
        local ok2, err = pcall(on_message, msg)
        if not ok2 then append("log", "frontend error: " .. tostring(err), "ErrorMsg") end
      end
    end
  end
end

local function on_stderr(_, data)
  if not S then return end
  for _, l in ipairs(data) do if l ~= "" then append("log", l, "ErrorMsg") end end
end

local function on_exit(_, code)
  if not S then return end
  S.job = nil
  for _, cs in pairs(S.cs) do cs.loading = false end
  chat_note("gcat stopped (exit " .. tostring(code) .. "). :Gcat restarts it.", code == 0 and "Comment" or "ErrorMsg")
  S.state = {}
  refresh()
end

-- ---------------------------------------------------------------- keys
local function nav_keys(b)
  local o = { buffer = b, silent = true, nowait = true }
  vim.keymap.set("n", "<Tab>", function() cycle(1) end, o)
  vim.keymap.set("n", "<S-Tab>", function() cycle(-1) end, o)
  vim.keymap.set("n", "q", function() M.back() end, o)
  vim.keymap.set("n", "<C-c>", interrupt, o)
  vim.keymap.set("n", "i", function() M.focus("chat") end, o)
  vim.keymap.set("n", ".", function() set_view(nil) end, o)
  vim.keymap.set("n", "?", function() submit("===h") end, o)
  vim.keymap.set("n", "gp", function() M.plan(true) end, o)
end

local function locate_prompt(default)
  input("locate (commit, file, branch, words, -S text): ", default or "", function(q)
    if q ~= "" then op("locate", { q = q }) end
  end)
end

local function undo_prompt(k)
  if k then
    if confirm("undo back to before op #" .. k .. "? (everything after it too; R redoes)") then op("undo", { k = k }) end
  else
    op("undo")
  end
end

--- keys of the document panes (STATUS, MAP, PLAN, BRANCHES, GITHUB)
local function pane_keys(b)
  nav_keys(b)
  local o = { buffer = b, silent = true, nowait = true }
  vim.keymap.set("n", "r", function() op("refresh") end, o)
  vim.keymap.set("n", "L", function() locate_prompt() end, o)
  vim.keymap.set("n", "U", function() undo_prompt() end, o)
  vim.keymap.set("n", "R", function() op("redo") end, o)
  vim.keymap.set("n", "c", function() M.commit(false) end, o)
  vim.keymap.set("n", "C", function() M.commit(true) end, o)
  vim.keymap.set("n", "gc", function() op("draft_commit") end, o)
  vim.keymap.set("n", "f", function() submit("!fetch --all --prune") end, o)
  vim.keymap.set("n", "F", function() submit("===pull") end, o)
  vim.keymap.set("n", "P", function() submit("===push") end, o)
end

-- STATUS: a row carries path + kind (conflicts|staged|unstaged|untracked), section, stash, op, pr, branch, file
local function status_keys(b)
  pane_keys(b)
  local o = { buffer = b, silent = true, nowait = true }
  local function row() return row_of("status") or {} end
  vim.keymap.set("n", "s", function()
    local r = row()
    if nn(r.path) then
      if r.kind == "conflicts" then return op("resolve", { path = r.path, how = "mark" }) end
      if r.kind == "staged" then return notify(r.path .. " is staged (u unstages it)") end
      return op("stage", { path = r.path, kind = r.kind })
    end
    if nn(r.section) then
      if r.section == "staged" then return notify("already staged") end
      if r.section == "conflicts" then return notify("a conflict at a time: o ours · t theirs · b both · a resolved", WARN) end
      return op("stage", { all = true })
    end
  end, o)
  vim.keymap.set("n", "S", function() op("stage", { all = true }) end, o)
  vim.keymap.set("n", "u", function()
    local r = row()
    if nn(r.path) and r.kind == "staged" then return op("unstage", { path = r.path }) end
    if r.section == "staged" then return op("unstage", { all = true }) end
    notify("u unstages a staged file (on STAGED's header: all of them)", WARN)
  end, o)
  vim.keymap.set("n", "x", function()
    local r = row()
    if nn(r.stash) then
      if confirm("drop " .. r.stash .. "? (U brings it back)") then op("stash", { act = "drop", ref = r.stash }) end
      return
    end
    if not nn(r.path) then return end
    if r.kind == "staged" then return notify("unstage it first (u), then x discards it", WARN) end
    if r.kind == "conflicts" then return notify("o / t / b resolve it · ===px aborts the operation", WARN) end
    local q = r.kind == "untracked" and ("delete " .. r.path .. "? (it is in the snapshot: U brings it back)")
      or ("discard your changes to " .. r.path .. "? (U brings them back)")
    if confirm(q) then op("discard", { path = r.path, kind = r.kind }) end
  end, o)
  local function enter()
    local r = row()
    if nn(r.path) then
      if r.kind == "conflicts" then return op("conflicts") end
      if r.kind == "untracked" then return op("locate", { q = r.path }) end
      return op("diff", { path = r.path, kind = r.kind })
    end
    if nn(r.op) then return op("op_show", { k = r.op }) end
    if nn(r.stash) then return op("diff", { path = "", rev = r.stash }) end
    if nn(r.pr) then return op("pr_show", { n = r.pr }) end
    if nn(r.branch) then return op("map_home") end
    if nn(r.file) then return notify(".git copy: " .. r.file) end
    if r.section == "conflicts" then return op("conflicts") end
    if r.section == "staged" then return op("diff", { path = "", kind = "staged" }) end
    if r.section == "unstaged" then return op("diff", { path = "", kind = "unstaged" }) end
  end
  vim.keymap.set("n", "<CR>", enter, o)
  vim.keymap.set("n", "=", enter, o)
  vim.keymap.set("n", "z", function()
    input("stash message (empty: “stashed on " .. (current() or "?") .. "”): ", "", function(m)
      op("stash", { act = "push", message = m ~= "" and m or nil })
    end)
  end, o)
  vim.keymap.set("n", "Z", function()
    local r = row()
    op("stash", { act = "pop", ref = nn(r.stash) and r.stash or "" })
  end, o)
  for key, how in pairs({ o = "ours", t = "theirs", b = "union", a = "mark" }) do
    vim.keymap.set("n", key, function()
      local r = row()
      if not (nn(r.path) and r.kind == "conflicts") then
        return notify(key .. " resolves a conflicted file (⚔ CONFLICTS)", WARN)
      end
      op("resolve", { path = r.path, how = how })
    end, o)
  end
  vim.keymap.set("n", "e", function()
    local r = row()
    if nn(r.path) then op("edit", { path = r.path }) end
  end, o)
  vim.keymap.set("n", "U", function()
    local r = row()
    undo_prompt(nn(r.op) and r.op or nil)
  end, o)
end

-- MAP: rows carry sha, path (+ rev, line, open), branch, tag, pr, op, url, kind = conflicts
local function map_keys(b)
  pane_keys(b)
  local o = { buffer = b, silent = true, nowait = true }
  local function row() return row_of("map") or {} end
  local function enter()
    local r = row()
    local d = S.docs.map or {}
    if d.kind == "conflicts" and nn(r.path) then return op("edit", { path = r.path, line = r.line }) end
    if nn(r.path) and nn(r.rev) then return op("diff", { path = r.path, rev = r.rev }) end
    if nn(r.sha) and nn(r.path) then return op("diff", { path = r.path, rev = r.sha }) end
    if nn(r.path) and r.open then return op("edit", { path = r.path, line = r.line }) end
    if nn(r.sha) then return op("locate", { q = r.sha }) end
    if nn(r.path) then return op("locate", { q = r.path }) end
    if nn(r.branch) then return op("locate", { q = r.branch }) end
    if nn(r.tag) then return op("locate", { q = r.tag }) end
    if nn(r.pr) then return op("pr_show", { n = r.pr }) end
    if nn(r.op) then return op("op_show", { k = r.op }) end
    if nn(r.url) then return open_url(r.url) end
  end
  vim.keymap.set("n", "<CR>", enter, o)
  vim.keymap.set("n", "<BS>", function() op("map_back") end, o)
  vim.keymap.set("n", "-", function() op("map_back") end, o)
  vim.keymap.set("n", "gm", function() op("map_home") end, o)
  vim.keymap.set("n", "y", function()
    local r = row()
    local v = nn(r.sha) and r.sha or nn(r.path) and r.path or nn(r.branch) and r.branch or nil
    if not v then return notify("nothing to yank on this line", WARN) end
    fn.setreg('"', v); pcall(fn.setreg, "+", v)
    notify("yanked " .. v)
  end, o)
  vim.keymap.set("n", "o", function()
    local r = row()
    local d = S.docs.map or {}
    if d.kind == "conflicts" and nn(r.path) then return op("resolve", { path = r.path, how = "ours" }) end
    if nn(r.path) then return op("edit", { path = r.path, line = r.line }) end
    if nn(r.url) then return open_url(r.url) end
    notify("no file on this line", WARN)
  end, o)
  for key, how in pairs({ t = "theirs", b = "union", a = "mark" }) do
    vim.keymap.set("n", key, function()
      local r = row()
      if (S.docs.map or {}).kind ~= "conflicts" or not nn(r.path) then
        return notify(key .. " resolves a file in the conflicts view (STATUS <CR> on a ⚔ file)", WARN)
      end
      op("resolve", { path = r.path, how = how })
    end, o)
  end
  vim.keymap.set("n", "e", function()
    local r = row()
    if nn(r.path) then op("edit", { path = r.path, line = r.line }) end
  end, o)
  local function jump(delta)
    local w = S.wins.map
    local buf = S.bufs.map
    local row0 = api.nvim_win_get_cursor(w)[1]
    local n = api.nvim_buf_line_count(buf)
    local i = row0 + delta
    while i >= 1 and i <= n do
      local l = api.nvim_buf_get_lines(buf, i - 1, i, false)[1] or ""
      if l:match("^%-%-%-%- ") or l:match("^diff %-%-git") then
        pcall(api.nvim_win_set_cursor, w, { i, 0 })
        vim.cmd("normal! zt")
        return
      end
      i = i + delta
    end
  end
  vim.keymap.set("n", "]]", function() jump(1) end, o)
  vim.keymap.set("n", "[[", function() jump(-1) end, o)
end

-- BRANCHES: rows carry branch (+ remote), fold, tag
local function branches_keys(b)
  pane_keys(b)
  local o = { buffer = b, silent = true, nowait = true }
  local function row() return row_of("branches") or {} end
  local function need_branch(f)
    return function()
      local r = row()
      if not nn(r.branch) then return notify("no branch on this line", WARN) end
      f(r)
    end
  end
  vim.keymap.set("n", "<CR>", function()
    local r = row()
    if nn(r.fold) then return op("fold", { id = r.fold }) end
    if nn(r.tag) then return op("locate", { q = r.tag }) end
    if not nn(r.branch) then return end
    if r.branch == current() then return op("map_home") end
    op("switch", { branch = r.branch, remote = r.remote and true or false })
  end, o)
  vim.keymap.set("n", "<LeftRelease>", function()
    vim.schedule(function()
      local r = row()
      if nn(r.fold) then op("fold", { id = r.fold }) end
    end)
  end, o)
  vim.keymap.set("n", "n", function()
    local r = row()
    local from = nn(r.branch) and r.branch or ""
    input("new branch" .. (from ~= "" and (" from " .. from) or " here") .. ": ", "", function(name)
      if name ~= "" then op("branch_new", { name = name, from = from }) end
    end)
  end, o)
  vim.keymap.set("n", "D", need_branch(function(r)
    if r.branch == current() then return notify("you are on " .. r.branch .. ": switch away first", WARN) end
    if confirm("delete " .. r.branch .. (r.remote and " on the remote" or "") .. "? (gcat checks it first: a plan)") then
      op("branch_delete", { branch = r.branch, remote = r.remote and true or false })
    end
  end), o)
  vim.keymap.set("n", "m", need_branch(function(r) op("merge", { src = r.branch }) end), o)
  vim.keymap.set("n", "r", need_branch(function(r) op("rebase", { onto = r.branch }) end), o)
  vim.keymap.set("n", "L", function()
    local r = row()
    if nn(r.branch) then return op("locate", { q = r.branch }) end
    if nn(r.tag) then return op("locate", { q = r.tag }) end
    locate_prompt()
  end, o)
  vim.keymap.set("n", "o", function()
    local r = row()
    if nn(r.fold) then op("fold", { id = r.fold }) end
  end, o)
  vim.keymap.set("n", "za", function()
    local r = row()
    if nn(r.fold) then op("fold", { id = r.fold }) end
  end, o)
  vim.keymap.set("n", "/", function()
    input("filter branches (empty: all): ", str((S.docs.branches or {}).filter), function(f) op("filter", { text = f }) end)
  end, o)
  vim.keymap.set("n", "C", function() op("plan_for", { kind = "cleanup" }) end, o)
  vim.keymap.set("n", "v", need_branch(function(r)
    if r.remote then return notify("a remote branch has no console", WARN) end
    set_view(r.branch)
    if valid_win(S.wins.chat) then pcall(api.nvim_win_set_cursor, S.wins.chat, { api.nvim_buf_line_count(api.nvim_win_get_buf(S.wins.chat)), 0 }) end
  end), o)
end

-- PLAN: rows carry plan, step
local function plan_keys(b)
  pane_keys(b)
  local o = { buffer = b, silent = true, nowait = true }
  vim.keymap.set("n", "a", function() plan_act("all") end, o)
  vim.keymap.set("n", "s", function() plan_act("step") end, o)
  vim.keymap.set("n", "c", function() plan_act("continue") end, o)
  vim.keymap.set("n", "k", function() plan_act("skip") end, o)
  vim.keymap.set("n", "x", function()
    local p = S.docs.plan or {}
    local q = p.status == "proposed" and ("drop p" .. str(p.n) .. "?") or ("abort p" .. str(p.n) .. "? (an operation in progress is aborted too; U undoes what ran)")
    if confirm(q) then plan_act("abort") end
  end, o)
  vim.keymap.set("n", "e", plan_edit, o)
  vim.keymap.set("n", "d", function()
    local r = row_of("plan") or {}
    if not nn(r.step) then return notify("no step on this line", WARN) end
    plan_act("drop_step", { step = r.step })
  end, o)
  vim.keymap.set("n", "U", function()
    local p = S.docs.plan or {}
    if not nn(p.n) then return undo_prompt() end
    if confirm("undo everything p" .. p.n .. " did? (the branches, index and files go back to before it)") then plan_act("undo") end
  end, o)
  vim.keymap.set("n", "<CR>", function()
    local r = row_of("plan") or {}
    if nn(r.plan) and r.plan ~= plan_n() then return op("plan", { act = "show", n = r.plan }) end
  end, o)
end

-- GITHUB: rows carry pr (+ url, branch), issue, run (+ bad), url
local function github_keys(b)
  pane_keys(b)
  local o = { buffer = b, silent = true, nowait = true }
  local function row() return row_of("github") or {} end
  vim.keymap.set("n", "<CR>", function()
    local r = row()
    if nn(r.pr) then return op("pr_show", { n = r.pr }) end
    if nn(r.url) then return open_url(r.url) end
  end, o)
  vim.keymap.set("n", "c", function()
    local r = row()
    if not nn(r.pr) then return notify("no pull request on this line", WARN) end
    op("gh", { act = "checkout", n = r.pr })
  end, o)
  vim.keymap.set("n", "m", function()
    local r = row()
    if not nn(r.pr) then return notify("no pull request on this line", WARN) end
    vim.ui.select({ "squash", "merge", "rebase" }, { prompt = "merge #" .. r.pr .. " by" }, function(m)
      if m then op("gh", { act = "merge", n = r.pr, method = m }) end
    end)
  end, o)
  vim.keymap.set("n", "R", function()
    local r = row()
    if not nn(r.run) then return notify("no Actions run on this line", WARN) end
    op("gh", { act = "rerun", run = r.run })
  end, o)
  vim.keymap.set("n", "o", function() open_url(row().url) end, o)
  vim.keymap.set("n", "p", function()
    local subject = git_out({ "log", "-1", "--format=%s" })[1] or ""
    input("new pull request for " .. (current() or "?") .. ", title: ", subject, function(title)
      if title == "" then return end
      local draft = fn.confirm("open it as a draft?", "&Ready\n&Draft", 1) == 2
      op("gh", { act = "create", title = title, draft = draft })
    end)
  end, o)
  vim.keymap.set("n", "T", function() submit("===gh token") end, o)
  vim.keymap.set("n", "r", function() op("gh", { act = "refresh" }) end, o)
end

--- GCAT's buffer for branch c ("": before there is a repository): a prompt buffer; its console comes from the backend
chat_buf = function(c)
  c = c or ""
  local b = S.chats[c]
  if valid_buf(b) then return b end
  b = api.nvim_create_buf(false, true)
  vim.bo[b].buftype = "prompt"
  vim.bo[b].bufhidden = "hide"
  vim.bo[b].filetype = "gcatchat"
  pcall(api.nvim_buf_set_name, b, "gcat://" .. (S.repo and S.repo.name or "-") .. "/console" .. (c ~= "" and ("/" .. c) or ""))
  fn.prompt_setprompt(b, PROMPT)
  fn.prompt_setcallback(b, function(text)
    vim.schedule(function() -- the typed line leaves the buffer: the backend echoes it (a token never)
      if not valid_buf(b) then return end
      local last = api.nvim_buf_line_count(b)
      for i = last - 1, math.max(1, last - 40), -1 do
        if api.nvim_buf_get_lines(b, i - 1, i, false)[1] == PROMPT .. text then
          api.nvim_buf_set_lines(b, i - 1, i, false, {})
          break
        end
      end
    end)
    submit(text, c)
  end)
  fn.prompt_setinterrupt(b, interrupt)
  nav_keys(b)
  S.chats[c], S.chatn[b] = b, c
  S.cs[c] = { loading = c ~= "" and S.job ~= nil and S.repo ~= nil, queue = {} }
  if S.cs[c].loading then op("hist", { c = c }) end
  return b
end

local function create_buffers()
  local bufs = {}
  for key, ft in pairs({ log = "gcatlog", iface = "gcatiface", status = "gcatstatus", map = "gcatmap", plan = "gcatplan",
    branches = "gcatbranches", github = "gcatgithub" }) do
    local b = api.nvim_create_buf(false, true)
    vim.bo[b].bufhidden = "hide"
    vim.bo[b].filetype = ft
    vim.bo[b].modifiable = false
    pcall(api.nvim_buf_set_name, b, "gcat://" .. (key == "log" and "llm" or key))
    bufs[key] = b
  end
  nav_keys(bufs.log)
  nav_keys(bufs.iface)
  status_keys(bufs.status)
  map_keys(bufs.map)
  plan_keys(bufs.plan)
  branches_keys(bufs.branches)
  github_keys(bufs.github)
  for key, text in pairs({ status = " STATUS — looking at the repository…", map = " MAP", plan = " PLAN — no plan",
    branches = " BRANCHES", github = " GITHUB — looking…" }) do
    vim.bo[bufs[key]].modifiable = true
    api.nvim_buf_set_lines(bufs[key], 0, -1, false, { text })
    vim.bo[bufs[key]].modifiable = false
  end
  -- the COMMIT editor: a buffer you write in; :w commits
  local cb = api.nvim_create_buf(false, true)
  vim.bo[cb].buftype = "acwrite"
  vim.bo[cb].bufhidden = "hide"
  vim.bo[cb].swapfile = false
  pcall(api.nvim_buf_set_name, cb, "gcat://COMMIT_EDITMSG")
  vim.bo[cb].filetype = "gitcommit"
  vim.bo[cb].textwidth = 72
  local co = { buffer = cb, silent = true, nowait = true }
  -- :w — the buffer counts as written at once; the commit (and the window changes) run just after the autocmd
  api.nvim_create_autocmd("BufWriteCmd", { buffer = cb, callback = function()
    vim.bo[cb].modified = false
    vim.schedule(commit_send)
  end })
  vim.keymap.set({ "n", "i" }, "<C-s>", function() commit_send() end, co)
  vim.keymap.set("n", "q", commit_close, co)
  vim.keymap.set("n", "gc", function() op("draft_commit") end, co)
  vim.keymap.set("n", "<Tab>", function() cycle(1) end, co)
  vim.keymap.set("n", "<S-Tab>", function() cycle(-1) end, co)
  bufs.commit = cb
  -- the PLAN editor: the steps still to run, one per line; :w saves
  local pb = api.nvim_create_buf(false, true)
  vim.bo[pb].buftype = "acwrite"
  vim.bo[pb].bufhidden = "hide"
  vim.bo[pb].swapfile = false
  pcall(api.nvim_buf_set_name, pb, "gcat://plan-edit")
  vim.bo[pb].filetype = "sh"
  local po = { buffer = pb, silent = true, nowait = true }
  api.nvim_create_autocmd("BufWriteCmd", { buffer = pb, callback = function()
    vim.bo[pb].modified = false
    vim.schedule(plan_save)
  end })
  vim.keymap.set({ "n", "i" }, "<C-s>", function() plan_save() end, po)
  vim.keymap.set("n", "q", plan_cancel, po)
  vim.keymap.set("n", "<Tab>", function() cycle(1) end, po)
  vim.keymap.set("n", "<S-Tab>", function() cycle(-1) end, po)
  bufs.planedit = pb
  return bufs
end

-- ---------------------------------------------------------------- lifecycle
local function normalize_args(args)
  args = args or vim.g.gcat_args or {}
  if type(args) == "string" then args = vim.split(args, "%s+", { trimempty = true }) end
  local out = {}
  for _, a in ipairs(args) do
    a = tostring(a)
    if a:match("^[%%~$]") then a = native(fn.expand(a)) end
    out[#out + 1] = a
  end
  -- "--port gml8" (or gml8:<name>): the LLM service gml8 provides, found on its bus; none up: g:LMSH_PORT, else 8080
  local ok, bus = pcall(function()
    return package.loaded.gml8bus or dofile(fn.fnamemodify(SCRIPT_DIR, ":h") .. "/gmlama/gml8bus.lua")
  end)
  if ok and type(bus) == "table" and bus.resolve_args then out = bus.resolve_args(out, { by = "gcat" }) end
  return out
end

function M.start(args, opts)
  opts = opts or {}
  if S and S.job then
    if opts.show ~= false then M.toggle() end
    return
  end
  args = normalize_args(args)
  local py = vim.g.gcat_python or (fn.has("win32") == 1 and fn.executable("python") == 1 and "python" or "python3")
  local cmd = { py, "-u", SCRIPT_DIR .. "/gcat.py", "--repo", native(opts.repo or fn.getcwd()) }
  vim.list_extend(cmd, args)
  local old = S
  S = { bufs = old and old.bufs or create_buffers(), wins = old and old.wins or {}, tab = old and old.tab, state = {},
    docs = {}, chats = {}, chatn = {}, cs = {}, repo = nil, plan_open = old and old.plan_open or false,
    commit_open = false, prev_tab = old and old.prev_tab or api.nvim_get_current_tabpage(),
    anchor = old and old.anchor or api.nvim_get_current_win() }
  if not in_tab() then S.prev_tab, S.anchor = api.nvim_get_current_tabpage(), api.nvim_get_current_win() end
  local inet_dir = native(vim.g.inet_dir and fn.expand(vim.g.inet_dir) or (fn.fnamemodify(SCRIPT_DIR, ":h") .. "/inet"))
  S.job = fn.jobstart(cmd, { cwd = SCRIPT_DIR, env = { INET_DIR = inet_dir, PYTHONIOENCODING = "utf-8" },
    on_stdout = on_stdout, on_stderr = on_stderr, on_exit = on_exit })
  if S.job <= 0 then
    S.job = nil
    notify("cannot start " .. table.concat(cmd, " "), ERROR)
  end
  if old and old.chats then -- a restart: consoles load again from the new backend
    if valid_win(S.wins.chat) then api.nvim_win_set_buf(S.wins.chat, chat_buf("")) end
    for _, b in pairs(old.chats) do if valid_buf(b) then pcall(api.nvim_buf_delete, b, { force = true }) end end
  end
  if S.job and opts.show ~= false then M.show() end
  if S.job and in_tab() then set_visible(true) end
end

local function ensure_started()
  if not (S and S.job) then M.start(nil, { show = false }) end
  return S and S.job
end

function M.ask(text)
  if not ensure_started() then return end
  submit(text)
end

function M.locate(q)
  if not ensure_started() then return end
  if not in_tab() then M.show() end
  if q and q ~= "" then op("locate", { q = q }) else locate_prompt() end
end

function M.quit()
  if not S then return end
  if S.job then
    send({ t = "quit" })
    local job = S.job
    vim.defer_fn(function() pcall(fn.jobstop, job) end, 4000)
  end
  if S.tab and api.nvim_tabpage_is_valid(S.tab) and #api.nvim_list_tabpages() > 1 then
    M.back()
    pcall(function() vim.cmd("tabclose " .. api.nvim_tabpage_get_number(S.tab)) end)
  end
  for _, b in pairs(S.bufs) do if valid_buf(b) then pcall(api.nvim_buf_delete, b, { force = true }) end end
  for _, b in pairs(S.chats or {}) do if valid_buf(b) then pcall(api.nvim_buf_delete, b, { force = true }) end end
  S = nil
end

--- true when the folder (default: Neovim's) is inside a git work tree (no process: .git upwards)
function M.is_git(dir)
  dir = dir or fn.getcwd()
  return fn.finddir(".git", fn.fnameescape(dir) .. ";") ~= "" or fn.findfile(".git", fn.fnameescape(dir) .. ";") ~= ""
end

--- at startup: in a git work tree, gcat starts in the background (no tab, no focus taken)
function M.autostart()
  if S and S.job then return end
  if #api.nvim_list_uis() == 0 then return end -- headless Neovim (scripts, other agents): never
  if not M.is_git() then return end
  M.start(nil, { show = false })
  if S and S.job then
    local name = fn.fnamemodify(fn.getcwd(), ":t")
    vim.defer_fn(function()
      if S and S.job then notify("watching " .. (S.repo and S.repo.name or name) .. " (gcatk: its tab)") end
    end, 1500)
  end
end

function M.status() return S and S.job and S.state.net or nil end
function M.running() return S ~= nil and S.job ~= nil end
M._session = function() return S end
M._send = send

local cmd = api.nvim_create_user_command
cmd("Gcat", function(o)
  if #o.fargs > 0 and not (S and S.job) then return M.start(o.fargs) end
  if #o.fargs > 0 then notify("already running (:GcatQuit first)", WARN) end
  M.toggle()
end, { nargs = "*", complete = "file", desc = "Start gcat / go to its tab / back" })
cmd("GcatToggle", function() M.toggle() end, { desc = "Go to the gcat tab / back" })
cmd("GcatAsk", function(o) M.ask(o.args) end, { nargs = "+", desc = "Type into gcat: a request, an answer, !git args, ===" })
cmd("GcatLocate", function(o) M.locate(o.args) end, { nargs = "*", desc = "Locate a commit / file / branch / words in MAP" })
cmd("GcatUndo", function(o)
  if not ensure_started() then return end
  submit(vim.trim("===u " .. o.args))
end, { nargs = "?", desc = "Undo the last change (or back to before op k)" })
cmd("GcatRedo", function() if ensure_started() then submit("===redo") end end, { desc = "Take the last undo back" })
cmd("GcatCommit", function(o)
  if not ensure_started() then return end
  if not in_tab() then M.show() end
  M.commit(o.bang)
end, { bang = true, desc = "The COMMIT editor (!: amend)" })
cmd("GcatPlan", function()
  if not ensure_started() then return end
  M.plan(true)
end, { desc = "The PLAN pane (again: closes it)" })
cmd("GcatStop", function() submit("===x") end, { desc = "Stop after this turn (===x)" })
cmd("GcatRepo", function(o)
  if not ensure_started() then return end
  submit(vim.trim("===repo " .. (o.args ~= "" and fn.fnamemodify(fn.expand(o.args), ":p") or fn.getcwd())))
end, { nargs = "?", complete = "dir", desc = "gcat on another repository (default: Neovim's folder)" })
cmd("GcatQuit", M.quit, { desc = "Stop gcat" })

if vim.g.gcat_toggle_key then
  vim.keymap.set({ "n", "i", "t" }, vim.g.gcat_toggle_key, function()
    if fn.mode() == "t" or fn.mode() == "i" then vim.cmd("stopinsert") end
    M.toggle()
  end, { silent = true, desc = "gcat tab: go / back" })
end

local aug = api.nvim_create_augroup("gcat", { clear = true })
api.nvim_create_autocmd("VimResized", { group = aug, callback = function() if in_tab() then sizes() end end })
api.nvim_create_autocmd("TabEnter", { group = aug, callback = function()
  if in_tab() then layout(); set_visible(true) end
end })
api.nvim_create_autocmd("TabLeave", { group = aug, callback = function() if in_tab() then set_visible(false) end end })
api.nvim_create_autocmd("TabClosed", { group = aug, callback = function()
  if S and S.tab and not api.nvim_tabpage_is_valid(S.tab) then
    S.tab, S.wins = nil, {}
    set_visible(false)
  end
end })
api.nvim_create_autocmd("VimLeavePre", { group = aug, callback = function() if S and S.job then send({ t = "quit" }) end end })
api.nvim_create_autocmd("WinEnter", { group = aug, callback = function()
  if not (S and in_tab()) then return end
  local w = api.nvim_get_current_win()
  if w ~= S.wins.chat and w ~= S.wins.commit and not (S.plan_editing and w == S.wins.plan) and fn.mode() == "i" then
    vim.cmd("stopinsert")
  end
end })
api.nvim_create_autocmd("WinClosed", { group = aug, callback = function(ev)
  if not S then return end
  local w = tonumber(ev.match)
  for key, x in pairs(S.wins) do
    if x == w then
      S.wins[key] = nil
      if key == "plan" then S.plan_open, S.plan_editing = false, nil end
      if key == "commit" then S.commit_open = false end
    end
  end
end })
-- a file you write: STATUS looks again (soon, once for a burst of writes)
local touch_timer
api.nvim_create_autocmd("BufWritePost", { group = aug, callback = function(ev)
  if not (S and S.job and repo_root()) then return end
  local path = fn.fnamemodify(ev.file, ":p")
  if path:sub(1, #S.repo.root) ~= S.repo.root then return end
  if touch_timer then touch_timer:stop() end
  touch_timer = vim.defer_fn(function() touch_timer = nil; op("touch", { path = path }) end, 300)
end })
-- Neovim moves to another folder: gcat follows when it is another repository
api.nvim_create_autocmd("DirChanged", { group = aug, callback = function()
  if S and S.job and M.is_git() then op("repo", { path = fn.getcwd() }) end
end })

package.loaded.gcat = M

-- ---------------------------------------------------------------- Intelligence Network
do
  local dir = vim.g.inet_dir and fn.expand(vim.g.inet_dir) or (fn.fnamemodify(SCRIPT_DIR, ":h") .. "/inet")
  local ok, inet = pcall(function() return package.loaded.inet or dofile(dir .. "/inet.lua") end)
  if ok and type(inet) == "table" and inet.register_agent then
    inet.register_agent("gcat", {
      join = function(p)
        if S and S.job then
          send({ t = "net", op = "join", name = p.name, purpose = p.purpose ~= "" and p.purpose or nil, hub = p.hub, network = p.network.name })
        else
          M.start(vim.list_extend(normalize_args(nil), inet.agent_args(p)))
        end
      end,
      leave = function() if S and S.job then send({ t = "net", op = "leave" }) end end,
      status = function() return M.status() end,
    })
  end
end

-- `:source gcat.lua` (gcat1) starts gcat and opens its tab, unless g:gcat_no_autostart is set.
if MODNAME == nil and not vim.g.gcat_no_autostart then M.start() end

return M
