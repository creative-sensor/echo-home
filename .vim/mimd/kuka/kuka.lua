-- kuka.lua: Neovim frontend of kuka, a Kubernetes cluster engineer agent (requires Neovim >= 0.10).
-- Loaded through ~/echo-home/.vim/mimd/vimpage_kuka (kuka1 · kukak).
--
-- The backend (kuka.py, same folder) looks after your Kubernetes clusters (the contexts of your kubeconfig files, kept
-- in clusters.yaml): it keeps each cluster's resource tree, learns from diagnostics (problems, events, nodes, top,
-- rollouts), troubleshoots from evidence (describe, logs, events), changes a cluster only with your approval (a dry
-- run and a diff first), backs up namespaces, and makes tools of its own for jobs that repeat. Its work lives in
-- CONTEXTS, nodes in Memgraph (:Kuka:KukaContext): ==== opens one from the context you stand on (a TAIL link); typing
-- under a context continues it, and the contexts around it (its tail, those that pinned or touched the same
-- resources) tell it what they found.
--
-- kuka has its own tab page:
--     ┌─ RESOURCES ───────┬─ DATA c3 · r12 · query · 24 rows ────┬─ CONTEXT ◆ c3 web keeps restarting ─ idle ┐
--     │ ▾ ⎈ mini k8s 1.31 │ ╭─ r12 · mini · query · 210 ms        │ ---- GOAL / NEXT / PINNED ----        │
--     │   ▸ ▤ nodes       │ │ get pods -n shop                    │ ---- FACTS / BENCH / TOOLS ----       │
--     │   ▾ ◫ shop  ⚠ 1   │ ╰─                                    │ ---- NEIGHBOURS ---- what they found  │
--     │     ▾ ▤ pods      │  name      │ ready │ status  │ restarts ├─ CONTEXTS kuka ──────────────────── 3 ┤
--     │       ● ▪ web-7d… │  web-7d9f… │ 0/1   │ CrashL… │ 12       │ ▶ c3 web keeps restarting  IDLE 1 r  │
--     ├─ KUKA ● c3 · request 2 · turn 3/8 · query ─ ⚡ :8080 ─┬─ LLM ─────────────────┬─ IFACE ─────────────┤
--     │ c3's console: turns, actions, results, answers         │ the stream (💭 dim)    │ (while joined)      │
--     └─────────────────────────────────────────────────────────┴───────────────────────┴─────────────────────┘
--   COMMAND (Q, on demand, under DATA): a kubectl / helm command or a YAML manifest; <CR> (normal) or <C-s> runs it on
--   the context's cluster (@cluster on the first line: another); E a dry run and a diff; B bench.
--   OPS (O, on demand, under DATA): the clusters kuka watches — nodes, pods, cpu/mem (metrics-server), the pods not
--   well, the workloads unavailable, the latest warnings — incidents, backups, the latest audited changes. The monitor
--   (--monitor) opens an incident (and a context for it) when a node goes NotReady, a pod crashes, is OOMKilled, cannot
--   pull its image or stays Pending, a workload is unavailable or the API does not answer, and learns from its fix.
--
-- One context at a time in KUKA, DATA and CONTEXT: the current one, or the one under CONTEXTS' cursor. DATA keeps every
-- result the context ever returned, drawn as it was (its view, its rows), when you come back to it.
--
--   :Kuka [args]        start / go to the kuka tab / back to your tab (kuka1, kukak; backend args from g:kuka_args)
--   :KukaAsk <text>     type into kuka without going to the tab · :KukaNew <text> (====) · :KukaContinue [text] (===c)
--   :KukaStop (===x) · :KukaQuery [command] the COMMAND editor · :KukaOps the OPS pane (again: closes it) · :KukaQuit
--   :InetJoin kuka / :InetLeave kuka
--
-- Options: g:kuka_python, g:kuka_args (list), g:kuka_bottom_height (rows or a fraction; 0.32),
--          g:kuka_schema_width (RESOURCES; 0.2), g:kuka_card_width (0.3), g:kuka_llm_width (0.32),
--          g:kuka_iface_width (0.24), g:kuka_ctxs_height (rows or a fraction of the right column; default: its lines,
--          ≤ 35%), g:kuka_query_height (COMMAND; 8), g:kuka_ops_height (rows or a fraction; 14), g:kuka_toggle_key,
--          g:kuka_no_autostart.
-- In the tab: <Tab>/<S-Tab> next/previous pane · q back to your tab · i the input · <C-c> stop after this turn ·
--        . back to the current context · Q the COMMAND editor · O the OPS pane.
-- Panes: n new context · c continue · x stop · / recall · r redraw.
--   KUKA      gH the whole console (it loads the last --console-lines; older requests: ===hi <words>)
--   RESOURCES <CR> / a click: pin the resource to the context (again: unpin) · o / a click on ▸▾: fold · K what it is
--             (with its facts) · d kubectl describe → DATA · y its YAML → DATA (Secrets masked) · L logs (a pod, a
--             workload's pods) · P profile its pods · B back up its namespace (a cluster: its backup: namespaces) ·
--             R read the cluster again.  ● pinned · ◦ the context touched it · ✎n facts · the icon's colour: running
--             / not well / on its way
--   DATA      ]] [[ next / previous result · v another view · + more rows / lines · K / <CR> the cell in full · yq yank
--             the command · Q edit it in COMMAND · e / E a dry run and a diff · B bench · R run it again · X the whole
--             output to a file · gX pick the format (csv / jsonl / raw) · o open the result's file (in your tab,
--             read-only)
--   CONTEXTS  the cursor shows that context · <CR> goes to it (it becomes current)
--   CONTEXT   <CR> on a neighbour or a magnet: show it · on a pinned resource: unpin · on a result or a bench: jump to
--             it in DATA · on an export (EXPORTS, a neighbour's ⇩): open the file · on the INCIDENT: go to its context
--             · m on a magnet: let it go · on a neighbour (or a context pulling): pull it in, a magnet now
-- Magnets: kuka never leaves the context you are in by itself. What you type and what it does there pull the related
-- contexts (Memgraph scores them); a strong one becomes a 🧲 magnet pinned to the context: kuka holds its loop, looks
-- aside in it, brings back what helps (CONTEXT's MAGNETS), and resumes. One whose pull fades is let go (◌).
--   OPS       <CR> on a cluster: its tree in RESOURCES · on a pod / a workload / a node: pin it · on an incident: go to
--             its context · on a backup: open the file · on an audit line: show its context · L logs · K describe ·
--             B back up (the pod's namespace; a cluster: its backup: namespaces) · r look again now · q / O close
-- Big results: a read with more rows than kuka keeps shows its first rows; the whole output is written to a file of the
-- context (⇩ under the rows: writing… / rows · size → the path; DATA's header counts the exports running).
-- Edge chips: CONTEXTS  IDLE · WORKING · WAITING (a question or an approval) · PAUSED · OPEN, then K8S <cluster>;
--             🧲 <pull> on the current context's magnets.

local MODNAME = ...

do -- sourced again: a running kuka keeps its session (only its tab is shown); a stopped one gives way to this load
  local old = package.loaded.kuka
  if MODNAME == nil and type(old) == "table" then
    if type(old.running) == "function" and old.running() then
      if not vim.g.kuka_no_autostart then old.show() end
      return old
    end
    if type(old.quit) == "function" then pcall(old.quit) end
  end
end

local M = {}
local api, fn = vim.api, vim.fn

local function native(path)
  if fn.has("win32") == 1 and path then
    local drive, rest = path:match("^[/\\]([a-zA-Z])[/\\](.*)$")
    if drive and fn.isdirectory(path) == 0 and fn.filereadable(path) == 0 then path = drive:upper() .. ":/" .. rest end
    path = path:gsub("\\", "/")
  end
  return path
end
local SCRIPT_DIR = native(fn.fnamemodify(debug.getinfo(1, "S").source:sub(2), ":p:h"))
local NS = api.nvim_create_namespace("kuka")
local NS_DOC = api.nvim_create_namespace("kuka_doc")
local NS_DATA = api.nvim_create_namespace("kuka_data")
local NS_PROMPT = api.nvim_create_namespace("kuka_prompt")
local PROMPT_CHIP = " KUKA " -- one chip in KUKA's Dark (its colour says where the line goes), then a space
local PROMPT = PROMPT_CHIP .. " "
local BOTTOM = { "chat", "log", "iface" }
local BADGE = { chat = "KUKA", log = "LLM", iface = "IFACE" }
local COLOR = { chat = "Main", log = "Llm", iface = "Iface" }
local S -- the session; nil when not running

-- ---------------------------------------------------------------- highlights (light first: solarized8_high)
local function set_hl()
  local d = function(name, spec) spec.default = true; api.nvim_set_hl(0, name, spec) end
  local light = vim.o.background == "light"
  local P = light and {
    Main = { bar = "#d6e4ee", fg = "#0d2d42", badge = "#2b6a94", on = "#fbf1c7", cbar = 153, cfg = 17, cb = 25, con = 230,
      mid = "#8fb6d0", mfg = "#08202f", cmid = 110, cmfg = 17 },
    Llm = { bar = "#cadbea", fg = "#0b2e3a", badge = "#076678", on = "#fbf1c7", cbar = 153, cfg = 23, cb = 24, con = 230,
      mid = "#7cacbc", mfg = "#08242e", cmid = 109, cmfg = 23 },
    Iface = { bar = "#e7cfdc", fg = "#3a1530", badge = "#8f3f71", on = "#fbf1c7", cbar = 225, cfg = 53, cb = 96, con = 230 },
    Schema = { bar = "#d5e6d3", fg = "#1d3b2a", badge = "#427b58", on = "#fbf1c7", cbar = 194, cfg = 22, cb = 29, con = 230,
      mid = "#9cc3a4", mfg = "#10261a", cmid = 108, cmfg = 22 },
    Data = { bar = "#d3e8e2", fg = "#0f3a33", badge = "#2a7d6e", on = "#fbf1c7", cbar = 194, cfg = 23, cb = 30, con = 230,
      mid = "#8cc2b5", mfg = "#0a2a24", cmid = 115, cmfg = 23 },
    Ctx = { bar = "#f2e5bc", fg = "#5a4209", badge = "#b57614", on = "#fbf1c7", cbar = 230, cfg = 94, cb = 136, con = 230,
      mid = "#dab979", mfg = "#3d2c05", cmid = 180, cmfg = 58 },
    List = { bar = "#e8dcef", fg = "#341a40", badge = "#7d4e96", on = "#fbf1c7", cbar = 225, cfg = 53, cb = 97, con = 230,
      mid = "#bf9fd0", mfg = "#26122f", cmid = 182, cmfg = 53 },
    Query = { bar = "#f5dccb", fg = "#4a2108", badge = "#af3a03", on = "#fbf1c7", cbar = 223, cfg = 94, cb = 130, con = 230,
      mid = "#e0a882", mfg = "#331604", cmid = 180, cmfg = 52 },
    Ask = { bar = "#f0d6ea", fg = "#4a1240", badge = "#a0447a", on = "#fbf1c7", cbar = 225, cfg = 53, cb = 132, con = 230 },
    Ops = { bar = "#dfe3e8", fg = "#1f2d3a", badge = "#4f6476", on = "#fbf1c7", cbar = 254, cfg = 236, cb = 60, con = 230,
      mid = "#a7b5c3", mfg = "#16212b", cmid = 146, cmfg = 235 },
  } or {
    Main = { bar = "#22324a", fg = "#d3e3f5", badge = "#7aa7d6", on = "#1d2021", cbar = 17, cfg = 189, cb = 110, con = 234,
      mid = "#3f5878", mfg = "#e6f0fb", cmid = 60, cmfg = 195 },
    Llm = { bar = "#2a3b48", fg = "#d5e4ee", badge = "#83a598", on = "#1d2021", cbar = 17, cfg = 189, cb = 109, con = 234,
      mid = "#455b60", mfg = "#e4eff6", cmid = 66, cmfg = 195 },
    Iface = { bar = "#43304a", fg = "#f0d8e8", badge = "#d3869b", on = "#1d2021", cbar = 53, cfg = 225, cb = 175, con = 234 },
    Schema = { bar = "#263b30", fg = "#cfe8d0", badge = "#8ec07c", on = "#1d2021", cbar = 22, cfg = 194, cb = 108, con = 234,
      mid = "#456b52", mfg = "#e6f4e2", cmid = 65, cmfg = 194 },
    Data = { bar = "#1f3a35", fg = "#cdeee6", badge = "#6fc2b0", on = "#1d2021", cbar = 23, cfg = 194, cb = 79, con = 234,
      mid = "#3c6b61", mfg = "#e2f6f0", cmid = 66, cmfg = 195 },
    Ctx = { bar = "#3c3418", fg = "#f2e5bc", badge = "#fabd2f", on = "#1d2021", cbar = 58, cfg = 230, cb = 214, con = 234,
      mid = "#755d1f", mfg = "#fbf0d0", cmid = 94, cmfg = 230 },
    List = { bar = "#36283f", fg = "#ecdcf5", badge = "#c39bd9", on = "#1d2021", cbar = 54, cfg = 225, cb = 183, con = 234,
      mid = "#5e4470", mfg = "#f5ebfb", cmid = 96, cmfg = 231 },
    Query = { bar = "#3d2818", fg = "#f6dcc8", badge = "#fe8019", on = "#1d2021", cbar = 52, cfg = 223, cb = 208, con = 234,
      mid = "#7a4a26", mfg = "#fbe9dc", cmid = 94, cmfg = 230 },
    Ask = { bar = "#45203f", fg = "#f6d8ee", badge = "#e08cc4", on = "#1d2021", cbar = 53, cfg = 225, cb = 176, con = 234 },
    Ops = { bar = "#2b3138", fg = "#d7dee6", badge = "#9db2c6", on = "#1d2021", cbar = 236, cfg = 254, cb = 110, con = 234,
      mid = "#4a5663", mfg = "#eef2f6", cmid = 59, cmfg = 255 },
  }
  local function dark(p)
    if light then return { bg = p.fg, fg = p.bar, bold = true, ctermbg = p.cfg, ctermfg = p.cbar, cterm = { bold = true } } end
    return { bg = p.on, fg = p.badge, bold = true, ctermbg = p.con, ctermfg = p.cb, cterm = { bold = true } }
  end
  for name, p in pairs(P) do
    d("Kuka" .. name .. "Bar", { bg = p.bar, fg = p.fg, ctermbg = p.cbar, ctermfg = p.cfg })
    d("Kuka" .. name .. "Badge", { bg = p.badge, fg = p.on, bold = true, ctermbg = p.cb, ctermfg = p.con, cterm = { bold = true } })
    d("Kuka" .. name .. "Dark", dark(p))
    if p.mid then
      d("Kuka" .. name .. "Mid", { bg = p.mid, fg = p.mfg, bold = true, ctermbg = p.cmid, ctermfg = p.cmfg, cterm = { bold = true } })
    end
  end
  d("KukaPrompt", dark(P.Main)) -- the prompt at KUKA's input line: one chip, KUKA's Dark
  d("KukaPromptAsk", dark(P.Ask)) -- … while kuka waits for an answer (a question, an approval)
  d("KukaPromptObj", dark(P.Ctx)) -- … after ====: the next line is the new context's goal
  d("KukaPromptOld", dark(P.List)) -- … under another context's console: the line continues THAT context
  local C = light and { orange = "#af3a03", grey = "#7c6f64", fg = "#3c3836", aqua = "#427b58", yellow = "#b57614",
    green = "#79740e", red = "#9d0006", blue = "#076678", purple = "#8f3f71", magenta = "#a0447a", cyan = "#0e6e8c",
    teal = "#2a7d6e", navy = "#2b5a8a", brown = "#8a5a1a" }
    or { orange = "#fe8019", grey = "#a89984", fg = "#ebdbb2", aqua = "#8ec07c", yellow = "#fabd2f", green = "#b8bb26",
      red = "#fb4934", blue = "#83a598", purple = "#d3869b", magenta = "#d386b4", cyan = "#7fd4ff", teal = "#6fc2b0",
      navy = "#7aa7d6", brown = "#d8a657" }
  local fg = light and 237 or 223
  local function t(name, col, cterm, style)
    local spec = { fg = col, ctermfg = cterm }
    if style then spec[style] = true; spec.cterm = { [style] = true } end
    d(name, spec)
  end
  -- the console: text colours only, no background on any line
  t("KukaTitle", C.cyan, 31, "bold")
  t("KukaTurn", C.grey, 246)
  t("KukaAct", C.blue, 24)
  t("KukaReason", C.grey, 246, "italic")
  t("KukaOk", C.green, 100)
  t("KukaErr", C.red, 124)
  t("KukaWarn", C.yellow, 136)
  t("KukaSay", C.magenta, 132)
  t("KukaObj", C.orange, 130, "bold")
  t("KukaAsk", C.purple, 96, "bold")
  t("KukaDone", C.green, 100, "bold")
  d("KukaDim", { link = "Comment" })
  t("KukaMove", C.cyan, 31)
  t("KukaUser", C.fg, fg, "bold")
  t("KukaThink", light and "#8a8a7a" or "#7c7a70", 244, "italic")
  -- documents (CONTEXT, CONTEXTS, RESOURCES)
  t("KukaSection", C.orange, 130, "bold")
  t("KukaLabel", C.grey, 246, "bold")
  t("KukaCtxN", C.blue, 24, "bold")
  t("KukaName", C.fg, fg, "bold")
  t("KukaCur", C.orange, 130, "bold")
  t("KukaFile", C.aqua, 29, "underline")
  t("KukaExport", C.green, 100, "bold")
  t("KukaPin", C.orange, 166, "bold")
  t("KukaPinned", C.orange, 166, "bold")
  t("KukaTouched", C.teal, 30)
  t("KukaFold", C.grey, 246)
  t("KukaSConn", C.navy, 25, "bold")
  t("KukaSDb", C.purple, 96, "bold")
  t("KukaSGroup", C.purple, 96)
  t("KukaSTable", C.teal, 30, "bold")
  t("KukaSView", C.cyan, 31)
  t("KukaSCol", C.fg, fg)
  t("KukaSIndex", C.yellow, 136)
  t("KukaInsight", C.brown, 130, "italic")
  t("KukaMagnet", light and "#6a3fb5" or "#c6a6ff", light and 97 or 183, "bold")
  -- DATA: result blocks
  t("KukaBoxEdge", C.navy, 25)
  t("KukaRid", C.blue, 24, "bold")
  t("KukaConnName", C.navy, 25, "bold")
  t("KukaKind", C.purple, 96, "bold")
  t("KukaWhen", C.grey, 246)
  t("KukaMeta", C.teal, 30)
  t("KukaQuery", C.brown, 94)
  t("KukaRule", light and "#b8b0a0" or "#5a554e", 249)
  t("KukaNull", light and "#b0a898" or "#6a655e", 248, "italic")
  t("KukaKey", C.navy, 25, "bold")
  t("KukaStr", C.green, 100)
  t("KukaPunct", C.grey, 246)
  t("KukaLabel", C.grey, 246, "bold")
  t("KukaRel", C.purple, 96)
  t("KukaBar", C.teal, 30)
  t("KukaBarHead", C.teal, 30, "bold")
  t("KukaTNum", C.blue, 24, "bold") -- column headers, tinted by type
  t("KukaTText", C.fg, fg, "bold")
  t("KukaTTime", C.purple, 96, "bold")
  t("KukaTBool", C.green, 100, "bold")
  t("KukaTJson", C.brown, 94, "bold")
  t("KukaTId", C.grey, 246, "bold")
  t("KukaVNum", C.blue, 24)
  t("KukaVId", C.grey, 246)
  t("KukaVTime", C.purple, 96)
  t("KukaVJson", C.brown, 94)
  t("KukaVTrue", C.green, 100)
  t("KukaVFalse", C.red, 124)
  t("KukaPlanOp", C.fg, fg, "bold")
  t("KukaPlanCool", C.teal, 30)
  t("KukaPlanWarm", C.yellow, 136)
  t("KukaPlanHot", C.red, 124, "bold")
  -- OPS: clusters, pods not well, incidents; logs in DATA
  t("KukaUp", C.green, 100, "bold")
  t("KukaDown", C.red, 124, "bold")
  t("KukaIncident", C.red, 124, "bold")
  t("KukaSev1", C.red, 124, "bold")
  t("KukaSev2", C.orange, 166, "bold")
  t("KukaSev3", C.yellow, 136)
  t("KukaLogErr", C.red, 124)
  t("KukaLogWarn", C.yellow, 136)
  t("KukaLogTime", C.grey, 246)
  -- heat: a numeric column's low → high values (text colours: cool → hot)
  local heat = light and { "#4f7a9a", "#2a7d6e", "#79740e", "#b56514", "#9d0006" }
    or { "#7aa7d6", "#6fc2b0", "#b8bb26", "#fe8019", "#fb4934" }
  local cheat = { 67, 30, 100, 130, 124 }
  for i = 1, 5 do t("KukaHeat" .. i, heat[i], cheat[i], i == 5 and "bold" or nil) end
  -- edge chips: a dark background and a bright text per state (any theme); the value in the same colours inverted
  for name, c in pairs({
    Up = { "#1f3d1f", "#b8f56a", 22, 154 }, Run = { "#102f45", "#7fd4ff", 24, 117 },
    Ask = { "#3d1838", "#f59ad8", 53, 212 }, Warn = { "#4a2a0a", "#ffaf5f", 94, 215 },
    Bad = { "#4a1414", "#ff6b6b", 52, 203 }, Old = { "#303030", "#bcbcbc", 236, 250 },
    Mag = { "#2e1f4d", "#c6a6ff", 54, 183 },
  }) do
    d("KukaEdge" .. name, { bg = c[1], fg = c[2], bold = true, ctermbg = c[3], ctermfg = c[4], cterm = { bold = true } })
    d("KukaEdge" .. name .. "Inv", { bg = c[2], fg = c[1], bold = true, ctermbg = c[4], ctermfg = c[3], cterm = { bold = true } })
  end
end
set_hl()
api.nvim_create_autocmd("ColorScheme", { callback = set_hl })

local function valid_win(w) return w and api.nvim_win_is_valid(w) end
local function valid_buf(b) return b and api.nvim_buf_is_valid(b) end
local function nn(v) return v ~= nil and v ~= vim.NIL end

local function notify(msg, level) vim.notify("kuka: " .. msg, level or vim.log.levels.INFO) end
local function send(msg)
  if S and S.job then fn.chansend(S.job, vim.json.encode(msg) .. "\n") end
end
local function esc(s) return (tostring(s or ""):gsub("%%", "%%%%")) end
local function in_tab() return S ~= nil and S.tab ~= nil and api.nvim_tabpage_is_valid(S.tab) and api.nvim_get_current_tabpage() == S.tab end
local function win_in_tab(w) return valid_win(w) and S.tab ~= nil and api.nvim_win_get_tabpage(w) == S.tab end

local function current() return S and S.state and nn(S.state.current) and S.state.current or nil end
--- the context KUKA, DATA and CONTEXT show (0: none yet)
local function shown()
  if not S then return 0 end
  return S.sview or current() or 0
end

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

-- ---------------------------------------------------------------- KUKA: one console per context
local function put_lines(buf, ns, at, lines, hls, replace_to)
  api.nvim_buf_set_lines(buf, at, replace_to or at, false, lines)
  for _, h in ipairs(hls or {}) do
    pcall(api.nvim_buf_set_extmark, buf, ns, at + h[1], h[2], { end_col = h[3], hl_group = h[4], priority = 60 })
  end
end

local function chat_end(buf) return api.nvim_buf_line_count(buf) - 1 end -- before the prompt line

local function chat_render(n, msg)
  local buf = S.chats[n]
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
  local n = msg.c
  local buf, cs = S.chats[n], S.cs[n]
  if not (valid_buf(buf) and cs and cs.loading) then return end
  put_lines(buf, NS, 0, msg.lines or {}, msg.hls or {})
  cs.loading = false
  local queued = cs.queue
  cs.queue = {}
  for _, q in ipairs(queued) do
    if not nn(q.seq) or q.seq > (msg.upto or 0) then chat_render(n, q) end
  end
  for _, w in ipairs(api.nvim_list_wins()) do
    if api.nvim_win_get_buf(w) == buf then pcall(api.nvim_win_set_cursor, w, { api.nvim_buf_line_count(buf), 0 }) end
  end
end

--- a console line: to its context's console (msg.c; none: the console KUKA shows now)
local function route(msg)
  local n = nn(msg.c) and msg.c or shown()
  local buf, cs = S.chats[n], S.cs[n]
  if not (valid_buf(buf) and cs) then return end -- not opened yet: its history comes when it is
  if cs.loading then cs.queue[#cs.queue + 1] = msg; return end
  chat_render(n, msg)
end

local chat_buf, data_buf -- (below: they need the keys)
local refresh_bars -- (below: the headers)

local function chat_note(text, hl)
  if not S then return end
  route({ t = "w", text = text, hl = hl })
end

-- ---------------------------------------------------------------- DATA: every result of a context, as blocks
-- ds.marks: {r, top, lines, body, nrows, cols, kind, view, query, conn, what, rows, ms, …} in buffer order
local function data_scroll(buf)
  for _, w in ipairs(api.nvim_list_wins()) do
    if api.nvim_win_get_buf(w) == buf and w ~= api.nvim_get_current_win() then
      local m = S.ds[S.datan[buf]] and S.ds[S.datan[buf]].marks or {}
      local last = m[#m]
      pcall(api.nvim_win_set_cursor, w, { last and (last.top + 1) or 1, 0 })
      pcall(api.nvim_win_call, w, function() vim.cmd("normal! zt") end)
    end
  end
end

local function data_add(n, msg)
  local buf, ds = S.datas[n], S.ds[n]
  if not (valid_buf(buf) and ds) then return end
  local mark = msg.mark or {}
  if nn(mark.r) and mark.r <= (ds.upto or 0) then return end
  vim.bo[buf].modifiable = true
  local top = api.nvim_buf_line_count(buf)
  if #ds.marks == 0 then -- the placeholder line goes
    api.nvim_buf_clear_namespace(buf, NS_DATA, 0, -1)
    top = 0
    put_lines(buf, NS_DATA, 0, msg.lines or {}, msg.hls or {}, -1)
  else
    put_lines(buf, NS_DATA, top, msg.lines or {}, msg.hls or {})
  end
  vim.bo[buf].modifiable = false
  mark.top = top
  ds.marks[#ds.marks + 1] = mark
  ds.upto = math.max(ds.upto or 0, tonumber(mark.r) or 0)
  data_scroll(buf)
  refresh_bars()
end

local function on_data(msg)
  local n = msg.c
  local buf, ds = S.datas[n], S.ds[n]
  if not (valid_buf(buf) and ds) then return end
  vim.bo[buf].modifiable = true
  api.nvim_buf_clear_namespace(buf, NS_DATA, 0, -1)
  put_lines(buf, NS_DATA, 0, msg.lines or {}, msg.hls or {}, -1)
  vim.bo[buf].modifiable = false
  ds.marks, ds.upto, ds.loading = msg.marks or {}, msg.upto or 0, false
  local queued = ds.queue
  ds.queue = {}
  for _, q in ipairs(queued) do data_add(n, q) end
  data_scroll(buf)
  refresh_bars()
end

local function on_result(msg)
  local n = msg.c
  local ds = S.ds[n]
  if not (ds and valid_buf(S.datas[n])) then return end
  if ds.loading then ds.queue[#ds.queue + 1] = msg; return end
  data_add(n, msg)
end

local function on_rerender(msg)
  local n = msg.c
  local buf, ds = S.datas[n], S.ds[n]
  if not (valid_buf(buf) and ds and not ds.loading) then return end
  for i, m in ipairs(ds.marks) do
    if m.r == msg.r then
      local new = msg.mark or {}
      local cur = valid_win(S.wins.data) and api.nvim_win_get_buf(S.wins.data) == buf and api.nvim_win_get_cursor(S.wins.data) or nil
      vim.bo[buf].modifiable = true
      api.nvim_buf_clear_namespace(buf, NS_DATA, m.top, m.top + m.lines)
      put_lines(buf, NS_DATA, m.top, msg.lines or {}, msg.hls or {}, m.top + m.lines)
      vim.bo[buf].modifiable = false
      local delta = #(msg.lines or {}) - m.lines
      new.top = m.top
      ds.marks[i] = new
      for j = i + 1, #ds.marks do ds.marks[j].top = ds.marks[j].top + delta end
      if cur then pcall(api.nvim_win_set_cursor, S.wins.data, { math.min(cur[1], api.nvim_buf_line_count(buf)), cur[2] }) end
      return refresh_bars()
    end
  end
end

--- the result block under DATA's cursor (and the cursor row, 0-based)
local function mark_at(row)
  local ds = S and S.ds[shown()]
  if not ds then return nil end
  for i = #ds.marks, 1, -1 do
    local m = ds.marks[i]
    if row >= m.top then return m, i end
  end
end

local function data_cursor()
  local w = S and S.wins.data
  if not valid_win(w) then return nil end
  local pos = api.nvim_win_get_cursor(w)
  local m, i = mark_at(pos[1] - 1)
  return m, pos[1] - 1, i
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

local function fmt_ms(ms)
  ms = tonumber(ms)
  if not ms then return "" end
  if ms < 1 then return string.format("%.2f ms", ms) end
  if ms < 100 then return string.format("%.1f ms", ms) end
  if ms < 10000 then return string.format("%.0f ms", ms) end
  return string.format("%.1f s", ms / 1000)
end

local function ctx_status(n)
  local rows = S and S.docs.ctxs and S.docs.ctxs.rows
  if type(rows) ~= "table" then return nil end
  for _, r in pairs(rows) do
    if type(r) == "table" and r.n == n and type(r.chips) == "table" and r.chips[1] then return tostring(r.chips[1][1]):lower() end
  end
end

local function conn_state(name)
  for _, c in ipairs(S and S.state and S.state.conns or {}) do
    if c.name == name then return c end
  end
end

local function main_chips()
  local st = S and S.state or {}
  local cy = nn(st.cyc) and st.cyc or nil
  local cur = current() or 0
  local n = shown()
  local rest, mid = {}, nil
  local work = cy and ("● c" .. tostring(cy.n) .. " · request " .. tostring(cy.k) .. " · turn " .. tostring(cy.turn)
    .. "/" .. tostring(cy.turns) .. ((nn(cy.act) and cy.act ~= "") and (" · " .. cy.act) or "")) or nil
  if n ~= 0 and n ~= cur then
    mid = "◇ c" .. n .. " · " .. tostring(ctx_status(n) or "?") .. " · history"
    if nn(st.pending) then rest[#rest + 1] = "❓ c" .. tostring(st.pending.c or cur) .. " waits for you"
    elseif work then rest[#rest + 1] = work end
  elseif nn(st.pending) then
    mid = st.pending.kind == "approve" and "❓ y/n/a" or "❓ answer"
  elseif st.awaiting then
    mid = "◆ new context"
  elseif work then
    mid = work
  elseif st.busy then
    mid = "● starting"
  else
    mid = S and S.job and "○ idle" or "✖ stopped"
  end
  if cy and nn(cy.streaming) and cy.streaming ~= "" then
    rest[#rest + 1] = (cy.streaming == "think" and "💭 " or "✍ ") .. kchars(cy.chars)
  end
  if st.dbusy then rest[#rest + 1] = "⎈ running a command" end
  local ops = type(st.ops) == "table" and st.ops or {}
  if (tonumber(ops.incidents) or 0) > 0 then
    rest[#rest + 1] = "⚠ " .. ops.incidents .. (ops.incidents == 1 and " incident" or " incidents")
  end
  if (tonumber(ops.down) or 0) > 0 then rest[#rest + 1] = "✘ " .. ops.down .. (ops.down == 1 and " cluster down" or " clusters down") end
  if (tonumber(ops.notwell) or 0) > 0 then rest[#rest + 1] = "▪ " .. ops.notwell .. " not well" end
  if (st.jobs or 0) > 0 then rest[#rest + 1] = st.jobs .. " queued" end
  if st.auto_yes then rest[#rest + 1] = "AUTO-YES" end
  if not joined() then rest[#rest + 1] = "🌐 off" end
  return { { mid, "Mid" }, { power_text(), "Dark" }, { table.concat(rest, " · "), "Bar", true } }
end

local function llm_chips()
  local st = S and S.state or {}
  local l = type(st.llm) == "table" and st.llm or {}
  if not l.up then return { { "no LLM answers on :" .. tostring(l.port or "?") .. " (! commands and === commands work)", "Mid", true } } end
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

local function fit(s, width)
  if fn.strdisplaywidth(s) <= width then return s end
  local n = fn.strchars(s)
  while n > 0 and fn.strdisplaywidth(fn.strcharpart(s, 0, n)) > width - 1 do n = n - 1 end
  return fn.strcharpart(s, 0, n) .. "…"
end

local function bar(color, badge, text, w)
  local room = api.nvim_win_get_width(w) - fn.strdisplaywidth(badge) - 3
  return "%#Kuka" .. color .. "Badge# " .. esc(badge) .. " %#Kuka" .. color .. "Bar# " .. esc(fit(text, math.max(1, room)))
end

local function chips(color, badge, parts, w)
  local head = " " .. badge .. " "
  local fixed = fn.strdisplaywidth(head)
  for _, p in ipairs(parts) do
    if p[1] ~= "" and not p[3] then fixed = fixed + fn.strdisplaywidth(" " .. p[1] .. " ") end
  end
  local out, last = { "%#Kuka" .. color .. "Badge#" .. esc(head) }, "Badge"
  for _, p in ipairs(parts) do
    if p[1] ~= "" then
      local text = p[3] and fit(p[1], math.max(1, api.nvim_win_get_width(w) - fixed - 2)) or p[1]
      out[#out + 1] = "%#Kuka" .. color .. p[2] .. "# " .. esc(text) .. " "
      last = p[2]
    end
  end
  if last ~= "Bar" then out[#out + 1] = "%#Kuka" .. color .. "Bar#" end
  return table.concat(out)
end

local function engine_of_ctx()   -- the context's cluster: (its guard, its name)
  local c = S and S.card or {}
  local cs = nn(c.conn) and conn_state(c.conn) or nil
  if cs then return cs.guard, cs.name end
  local conns = S and S.state and S.state.conns or {}
  if #conns == 1 then return conns[1].guard, conns[1].name end
  return nil, nil
end

refresh_bars = function()
  if not S then return end
  for _, key in ipairs(BOTTOM) do
    local w = S.wins[key]
    if valid_win(w) then
      vim.wo[w].winbar = CHIPS[key] and chips(COLOR[key], BADGE[key], CHIPS[key](), w) or bar(COLOR[key], BADGE[key], net_status(), w)
    end
  end
  local st = S.state or {}
  local w = S.wins.card
  if valid_win(w) then
    local c = S.card or {}
    local cur = nn(c.c) and c.c == st.current
    local nm = tonumber(c.magnets) or 0
    vim.wo[w].winbar = chips("Ctx", "CONTEXT", {
      { nn(c.c) and ((cur and "◆ c" or "◇ c") .. tostring(c.c) .. " " .. tostring(c.title or "")) or "no context yet", "Mid", true },
      { nm > 0 and ("🧲 " .. nm) or "", "Dark" },
      { nn(c.status) and tostring(c.status) or "", "Dark" },
    }, w)
  end
  w = S.wins.ctxs
  if valid_win(w) then
    vim.wo[w].winbar = chips("List", "CONTEXTS", { { tostring(st.space or ""), "Mid", true }, { tostring(S.ctxs_total or 0), "Dark" } }, w)
  end
  w = S.wins.schema
  if valid_win(w) then
    local parts = {}
    for _, c in ipairs(st.conns or {}) do
      parts[#parts + 1] = tostring(c.name) .. (c.status == "up" and " ●" or c.status == "down" and " ✘"
        or c.status == "?" and " ○" or " …") .. ((c.guard == "prod" or c.guard == "readonly") and (" " .. c.guard:upper()) or "")
    end
    vim.wo[w].winbar = chips("Schema", "RESOURCES", {
      { #parts > 0 and table.concat(parts, "  ") or "no clusters (===a)", "Mid", true },
      { tostring(S.pins or 0) .. " pinned", "Dark" },
    }, w)
  end
  w = S.wins.data
  if valid_win(w) then
    local n = shown()
    local ds = S.ds[n]
    local m = (api.nvim_win_get_buf(w) == S.datas[n]) and data_cursor() or nil
    local what = m and ("r" .. tostring(m.r) .. " · " .. tostring(m.conn or "") .. " · " .. tostring(m.what or m.kind)
      .. (nn(m.rows) and (" · " .. tostring(m.rows) .. " rows") or "") .. (nn(m.ms) and (" · " .. fmt_ms(m.ms)) or "")
      .. ((nn(m.view) and m.view ~= "table" and m.view ~= "") and (" · " .. m.view) or "")
      .. (nn(m.file) and " · ⇩ file" or m.export == "running" and " · ⇩ writing" or "")) or "no results yet"
    local nx = tonumber(st.exports) or 0
    vim.wo[w].winbar = chips("Data", "DATA", {
      { (n ~= 0 and ("c" .. n .. " · ") or "") .. what, "Mid", true },
      { tostring(ds and #ds.marks or 0) .. " results" .. (nx > 0 and (" · ⇩ " .. nx .. " exporting") or ""), "Dark" },
    }, w)
  end
  w = S.wins.ops
  if valid_win(w) then
    local o = type(st.ops) == "table" and st.ops or {}
    local nc, every = tonumber(o.clusters) or 0, tonumber(o.monitor) or 0
    local host = (every > 0 and ("monitor every " .. string.format("%.0f", every) .. " s") or "monitor off (===mon on)")
      .. " · " .. (nc > 0 and (nc .. (nc == 1 and " cluster" or " clusters") .. " watched") or "no cluster watched (===mon + <cluster>)")
      .. ((tonumber(o.nodes_bad) or 0) > 0 and (" · ▣ " .. o.nodes_bad .. " nodes not ready") or "")
    local inc, down, nw = tonumber(o.incidents) or 0, tonumber(o.down) or 0, tonumber(o.notwell) or 0
    vim.wo[w].winbar = chips("Ops", "OPS", {
      { host, "Mid", true },
      { inc > 0 and ("⚠ " .. inc .. (inc == 1 and " incident" or " incidents")) or "✔ no incidents", "Dark" },
      { down > 0 and ("✘ " .. down .. " down") or "", "Dark" },
      { nw > 0 and ("▪ " .. nw .. " not well") or "", "Dark" },
    }, w)
  end
  w = S.wins.query
  if valid_win(w) then
    local guard, name = engine_of_ctx()
    vim.wo[w].winbar = chips("Query", "COMMAND", {
      { (shown() ~= 0 and ("c" .. shown() .. " → ") or "") .. (name or "which cluster? @cluster on the first line"), "Mid", true },
      { (guard == "prod" or guard == "readonly") and guard:upper() or "", "Dark" },
      { "kubectl · helm · manifest", "Dark" },
    }, w)
  end
end

-- ---------------------------------------------------------------- the input
local function prompt_hl(buf)
  local st = S and S.state or {}
  local n = S and S.chatn[buf] or 0
  local cur = current() or 0
  local live = n == 0 or n == cur
  if nn(st.pending) and live then return "KukaPromptAsk" end
  if st.awaiting and live then return "KukaPromptObj" end
  if not live then return "KukaPromptOld" end
  return "KukaPrompt"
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

local function submit(text, n)
  text = vim.trim(text or "")
  if text == "" then return end
  if not (S and S.job) then return notify("not running (:Kuka)", vim.log.levels.WARN) end
  if n == nil then n = shown() end
  send({ t = "input", text = text, c = n ~= 0 and n or nil })
end

local function interrupt() send({ t = "cancel" }) end

-- ---------------------------------------------------------------- layout
local function pane_opts(w, wrap)
  vim.wo[w].wrap = wrap
  vim.wo[w].number, vim.wo[w].relativenumber, vim.wo[w].list = false, false, false
  vim.wo[w].signcolumn, vim.wo[w].foldcolumn = "no", "0"
  vim.wo[w].cursorline = false
end

local function chat_opts(w)
  pane_opts(w, true)
  vim.wo[w].breakindent, vim.wo[w].breakindentopt = true, "shift:2"
  vim.wo[w].winhighlight = "WinBar:KukaMainBar,WinBarNC:KukaMainBar"
end

local function data_opts(w)
  pane_opts(w, false) -- tables keep their columns: scroll sideways (zl / zh)
  vim.wo[w].cursorline = true
  vim.wo[w].sidescrolloff = 4
  vim.wo[w].winhighlight = "WinBar:KukaDataBar,WinBarNC:KukaDataBar,CursorLine:CursorLine"
end

local function frac(v, default, whole)
  local x = tonumber(v) or default
  return x < 1 and math.floor(whole * x) or math.floor(x)
end

local function sizes()
  if not (S and in_tab()) then return end
  local avail = vim.o.lines - vim.o.cmdheight - 1
  local h = math.max(6, math.min(frac(vim.g.kuka_bottom_height, 0.32, avail), avail - 12))
  local cols = vim.o.columns
  for _, key in ipairs(BOTTOM) do
    local w = S.wins[key]
    if valid_win(w) then pcall(api.nvim_win_set_height, w, h); vim.wo[w].winfixheight = true end
  end
  if valid_win(S.wins.log) then pcall(api.nvim_win_set_width, S.wins.log, frac(vim.g.kuka_llm_width, 0.32, cols)) end
  if valid_win(S.wins.iface) then pcall(api.nvim_win_set_width, S.wins.iface, frac(vim.g.kuka_iface_width, 0.24, cols)) end
  if valid_win(S.wins.schema) then
    pcall(api.nvim_win_set_width, S.wins.schema, frac(vim.g.kuka_schema_width, 0.2, cols))
    vim.wo[S.wins.schema].winfixwidth = true
  end
  if valid_win(S.wins.card) then
    pcall(api.nvim_win_set_width, S.wins.card, frac(vim.g.kuka_card_width, 0.3, cols))
    vim.wo[S.wins.card].winfixwidth = true
  end
  if valid_win(S.wins.query) then
    pcall(api.nvim_win_set_height, S.wins.query, frac(vim.g.kuka_query_height, 8, avail))
    vim.wo[S.wins.query].winfixheight = true
  end
  if valid_win(S.wins.ops) then
    pcall(api.nvim_win_set_height, S.wins.ops, frac(vim.g.kuka_ops_height, 14, avail))
    vim.wo[S.wins.ops].winfixheight = true
  end
  local top = avail - h - 1
  if valid_win(S.wins.ctxs) then
    local n = valid_buf(S.bufs.ctxs) and api.nvim_buf_line_count(S.bufs.ctxs) or 3
    local want = vim.g.kuka_ctxs_height and frac(vim.g.kuka_ctxs_height, 0.35, top) or math.min(n, math.floor(top * 0.35))
    vim.wo[S.wins.ctxs].winfixheight = false
    pcall(api.nvim_win_set_height, S.wins.ctxs, math.max(3, want))
    vim.wo[S.wins.ctxs].winfixheight = true
  end
end

--- KUKA's and DATA's windows show the console and the results of shown()
local function show_ctx()
  if not S then return end
  local n = shown()
  local buf = chat_buf(n)
  local w = S.wins.chat
  if valid_win(w) and api.nvim_win_get_buf(w) ~= buf then
    local insert = api.nvim_get_current_win() == w and fn.mode() == "i"
    api.nvim_win_set_buf(w, buf)
    chat_opts(w)
    pcall(api.nvim_win_set_cursor, w, { api.nvim_buf_line_count(buf), 0 })
    if insert then vim.cmd("startinsert!") end
  end
  local db = data_buf(n)
  w = S.wins.data
  if valid_win(w) and api.nvim_win_get_buf(w) ~= db then
    api.nvim_win_set_buf(w, db)
    data_opts(w)
    data_scroll(db)
  end
end

local function layout()
  if not S then return end
  if not (S.tab and api.nvim_tabpage_is_valid(S.tab)) then
    vim.cmd("tabnew")
    S.tab = api.nvim_get_current_tabpage()
    local scratch = api.nvim_get_current_buf()
    local w = api.nvim_get_current_win()
    local db = data_buf(shown())
    api.nvim_win_set_buf(w, db)
    if api.nvim_buf_get_name(scratch) == "" and scratch ~= db then pcall(api.nvim_buf_delete, scratch, { force = true }) end
    S.wins = { data = w }
  end
  if not in_tab() then return end
  local W = S.wins
  for _, key in ipairs({ "schema", "data", "query", "ops", "card", "ctxs", "chat", "log", "iface" }) do
    if W[key] and not win_in_tab(W[key]) then W[key] = nil end
  end
  if not W.data then W.data = api.nvim_open_win(data_buf(shown()), false, { split = "above", win = -1 }) end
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
    if api.nvim_get_current_win() == W.iface then api.nvim_set_current_win(W.chat) end
    pcall(api.nvim_win_close, W.iface, true)
    W.iface = nil
  end
  if not W.schema then W.schema = api.nvim_open_win(S.bufs.schema, false, { split = "left", win = W.data }) end
  if not W.card then W.card = api.nvim_open_win(S.bufs.card, false, { split = "right", win = W.data }) end
  if not W.ctxs then W.ctxs = api.nvim_open_win(S.bufs.ctxs, false, { split = "below", win = W.card }) end
  if S.query_open and not W.query then
    W.query = api.nvim_open_win(S.bufs.query, false, { split = "below", win = W.data })
  elseif not S.query_open and W.query then
    if api.nvim_get_current_win() == W.query then api.nvim_set_current_win(W.data) end
    pcall(api.nvim_win_close, W.query, true)
    W.query = nil
  end
  if S.ops_open and not W.ops then
    W.ops = api.nvim_open_win(S.bufs.ops, false, { split = "below", win = W.query or W.data })
    send({ t = "op", op = "ops" }) -- the backend looks at the machine now
  elseif not S.ops_open and W.ops then
    if api.nvim_get_current_win() == W.ops then api.nvim_set_current_win(W.data) end
    pcall(api.nvim_win_close, W.ops, true)
    W.ops = nil
  end
  chat_opts(W.chat)
  data_opts(W.data)
  for _, key in ipairs({ "log", "iface" }) do
    local w = W[key]
    if valid_win(w) then
      pane_opts(w, true)
      vim.wo[w].winhighlight = ("WinBar:Kuka%s,WinBarNC:Kuka%s"):gsub("%%s", COLOR[key] .. "Bar")
    end
  end
  for key, color in pairs({ card = "Ctx", ctxs = "List", schema = "Schema" }) do
    local w = W[key]
    pane_opts(w, key == "card")
    vim.wo[w].linebreak, vim.wo[w].breakindent = true, true
    vim.wo[w].cursorline = key ~= "card"
    vim.wo[w].winhighlight = ("WinBar:Kuka%sBar,WinBarNC:Kuka%sBar"):format(color, color)
  end
  if valid_win(W.ops) then
    pane_opts(W.ops, false)
    vim.wo[W.ops].cursorline = true
    vim.wo[W.ops].winhighlight = "WinBar:KukaOpsBar,WinBarNC:KukaOpsBar"
  end
  if valid_win(W.query) then
    pane_opts(W.query, true)
    vim.wo[W.query].number = true
    vim.wo[W.query].winhighlight = "WinBar:KukaQueryBar,WinBarNC:KukaQueryBar"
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
  for row, r in pairs(rows or {}) do
    if type(r) == "table" and nn(r.chips) then
      local vt = {}
      for _, c in ipairs(r.chips) do
        local edge = "KukaEdge" .. tostring(c[3] or "Old")
        vt[#vt + 1] = { " " .. tostring(c[1]) .. " ", edge }
        vt[#vt + 1] = { " " .. tostring(c[2]) .. " ", edge .. "Inv" }
      end
      pcall(api.nvim_buf_set_extmark, buf, NS_DOC, tonumber(row), 0, { virt_text = vt, virt_text_pos = "right_align", priority = 80 })
    end
  end
end

local function row_of(key)
  local w = S and S.wins[key]
  if not valid_win(w) then return nil end
  local doc = S.docs[key]
  local r = doc and doc.rows and doc.rows[tostring(api.nvim_win_get_cursor(w)[1] - 1)]
  return type(r) == "table" and r or nil
end

local function ctxs_cursor(n, force)
  local w = S.wins.ctxs
  if not (valid_win(w) and n and S.docs.ctxs) or (api.nvim_get_current_win() == w and not force) then return end
  for row, r in pairs(S.docs.ctxs.rows or {}) do
    if type(r) == "table" and r.n == n then pcall(api.nvim_win_set_cursor, w, { tonumber(row) + 1, 0 }) end
  end
end

-- ---------------------------------------------------------------- floats (a cell in full, an object's description)
local function float(title, text, ft)
  local lines = vim.split(tostring(text or ""), "\n", { plain = true })
  local width = 20
  for _, l in ipairs(lines) do width = math.max(width, fn.strdisplaywidth(l)) end
  width = math.min(width + 2, math.floor(vim.o.columns * 0.8))
  local height = math.min(#lines, math.floor(vim.o.lines * 0.7))
  local b = api.nvim_create_buf(false, true)
  api.nvim_buf_set_lines(b, 0, -1, false, lines)
  vim.bo[b].bufhidden, vim.bo[b].modifiable = "wipe", false
  if ft then vim.bo[b].filetype = ft end
  local w = api.nvim_open_win(b, true, { relative = "editor", row = math.floor((vim.o.lines - height) / 2) - 1,
    col = math.floor((vim.o.columns - width) / 2), width = width, height = math.max(1, height), style = "minimal",
    border = "rounded", title = " " .. short(title, width - 4) .. " ", title_pos = "left" })
  vim.wo[w].wrap = true
  for _, k in ipairs({ "q", "<Esc>", "K", "<CR>" }) do
    vim.keymap.set("n", k, function() pcall(api.nvim_win_close, w, true) end, { buffer = b, silent = true, nowait = true })
  end
end

-- ---------------------------------------------------------------- the COMMAND editor (internally: query)
--- a manifest is YAML; a kubectl / helm command reads best as a shell line
local function query_ft(text)
  local first = vim.trim(((text or ""):gsub("^@[%w%._%-]+%s*", ""):match("^[^\n]*")) or "")
  if first == "" or first:match("^apiVersion") or first:match("^kind:") or first:match("^%-%-%-") or first:match("^#") then
    return "yaml"
  end
  return "sh"
end

local function query_text()
  local b = S and S.bufs.query
  if not valid_buf(b) then return "" end
  return vim.trim(table.concat(api.nvim_buf_get_lines(b, 0, -1, false), "\n"))
end

local function run_query(kind)
  local q = query_text()
  if q == "" then return notify("the COMMAND editor is empty", vim.log.levels.WARN) end
  local conn
  local first, rest = q:match("^@([%w%._%-]+)%s+(.*)$")
  if first then conn, q = first, rest end
  local n = shown()
  send({ t = "op", op = "query", q = q, conn = conn, kind = kind or "query", c = n ~= 0 and n or nil })
end

function M.query(text)
  if not S then return end
  S.query_open = true
  if text and text ~= "" then
    local b = S.bufs.query
    api.nvim_buf_set_lines(b, 0, -1, false, vim.split(text, "\n", { plain = true }))
  end
  local ft = query_ft(text and text ~= "" and text or query_text())
  if vim.bo[S.bufs.query].filetype ~= ft then vim.bo[S.bufs.query].filetype = ft end
  if not in_tab() then M.show() end
  layout()
  if valid_win(S.wins.query) then api.nvim_set_current_win(S.wins.query) end
end

local function close_query()
  if not S then return end
  S.query_open = false
  layout()
  M.focus("data")
end

-- ---------------------------------------------------------------- the OPS pane (on demand)
--- open it (and go to it); open and shown: close it
function M.ops(toggle)
  if not S then return end
  if toggle and S.ops_open and in_tab() and valid_win(S.wins.ops) then
    S.ops_open = false
    layout()
    return M.focus("data")
  end
  S.ops_open = true
  if not in_tab() then M.show() end
  layout()
  if valid_win(S.wins.ops) then api.nvim_set_current_win(S.wins.ops); vim.cmd("stopinsert") end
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

local ORDER = { "schema", "data", "query", "ops", "card", "ctxs", "chat", "log", "iface" }
local function cycle(delta)
  if not (S and in_tab()) then return end
  local list = {}
  for _, k in ipairs(ORDER) do if valid_win(S.wins[k]) then list[#list + 1] = k end end
  if #list == 0 then return end
  local i = 1
  for n, k in ipairs(list) do if S.wins[k] == api.nvim_get_current_win() then i = n end end
  M.focus(list[(i - 1 + delta) % #list + 1])
end

function M.show()
  if not S then return M.start() end
  if not in_tab() then
    S.prev_tab = api.nvim_get_current_tabpage()
    S.anchor = api.nvim_get_current_win()
  end
  if S.tab and api.nvim_tabpage_is_valid(S.tab) then api.nvim_set_current_tabpage(S.tab) end
  layout()
  M.focus("chat")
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

-- ---------------------------------------------------------------- which context the panes show
local function set_view(n)
  if not S then return end
  if n == current() then n = nil end
  S.sview = n
  if S.view_sent ~= (n or 0) then
    S.view_sent = n or 0
    send({ t = "op", op = "view", c = n })
  end
  show_ctx()
  refresh_bars()
end

local view_timer
local function view_soon()
  if view_timer then view_timer:stop() end
  view_timer = vim.defer_fn(function()
    view_timer = nil
    local r = S and row_of("ctxs")
    if r and nn(r.n) then set_view(r.n) end
  end, 120)
end

local function view(n)
  if not (S and n) then return end
  set_view(n)
  ctxs_cursor(n, true)
end

--- DATA: put the cursor on result r (of the context shown)
local function goto_result(r)
  local ds = S and S.ds[shown()]
  if not (ds and valid_win(S.wins.data)) then return end
  for _, m in ipairs(ds.marks) do
    if m.r == r then
      api.nvim_set_current_win(S.wins.data)
      pcall(api.nvim_win_set_cursor, S.wins.data, { m.top + 1, 0 })
      vim.cmd("normal! zt")
      return
    end
  end
end

-- ---------------------------------------------------------------- backend messages
local function on_doc(key, msg)
  local buf = S.bufs[key]
  if not valid_buf(buf) then return end
  local w = S.wins[key]
  local keep = valid_win(w) and api.nvim_win_get_buf(w) == buf and api.nvim_win_get_cursor(w) or nil
  S.docs[key] = msg
  set_doc(buf, msg.lines, msg.hls, msg.rows)
  if keep and key ~= "ctxs" then pcall(api.nvim_win_set_cursor, w, { math.min(keep[1], api.nvim_buf_line_count(buf)), keep[2] }) end
  if key == "card" then
    S.card = { c = nn(msg.c) and msg.c or nil, title = msg.title, status = msg.status,
      conn = (nn(msg.conn) and msg.conn ~= "") and msg.conn or nil, magnets = nn(msg.magnets) and msg.magnets or 0 }
  elseif key == "schema" then
    local pins = 0
    for _, r in pairs(msg.rows or {}) do if type(r) == "table" and r.pinned then pins = pins + 1 end end
    S.pins = pins
  elseif key == "ctxs" then
    S.ctxs_total = msg.total
    local cur = nn(msg.cur) and msg.cur or nil
    if cur ~= S.ctxs_cur then
      S.ctxs_cur = cur
      if not S.sview then ctxs_cursor(cur) end
    elseif not S.sview then
      ctxs_cursor(cur)
    else
      ctxs_cursor(S.sview)
    end
    if in_tab() then sizes() end
  end
  refresh_bars()
end

local function on_state(msg)
  local was_joined = joined()
  S.state = msg
  local cur = current()
  if cur ~= S.last_cur then -- ==== or a goto: the panes follow the new current context
    S.last_cur, S.sview, S.view_sent = cur, nil, nil
    show_ctx()
    ctxs_cursor(cur)
  end
  if joined() ~= was_joined then refresh() else refresh_bars() end
end

local function on_message(msg)
  if msg.t == "w" then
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
  elseif msg.t == "hist" then
    on_hist(msg)
  elseif msg.t == "data" then
    on_data(msg)
  elseif msg.t == "result" then
    on_result(msg)
  elseif msg.t == "rerender" then
    on_rerender(msg)
  elseif msg.t == "state" then
    on_state(msg)
  elseif msg.t == "card" or msg.t == "ctxs" or msg.t == "schema" or msg.t == "ops" then
    on_doc(msg.t, msg)
  elseif msg.t == "cell" or msg.t == "info" then
    float(msg.title or "", msg.text or "", msg.t == "cell" and (tostring(msg.text or ""):match("^%s*[%[{]") and "json" or nil) or nil)
  elseif msg.t == "ask" then
    local what = (msg.kind == "approve" and "approve " or "asks: ") .. tostring(msg.text or "")
    if in_tab() then
      set_view(nil)
      if api.nvim_get_current_win() ~= S.wins.chat then M.focus("chat") end
    else
      notify(what .. "  (kukak: answer in its tab, or :KukaAsk <answer>)", vim.log.levels.WARN)
    end
  elseif msg.t == "alert" then
    if not in_tab() then notify(msg.text or "", vim.log.levels.WARN) end
  elseif msg.t == "exit" then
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
  for _, ds in pairs(S.ds) do ds.loading = false end
  chat_note("kuka stopped (exit " .. tostring(code) .. "). :Kuka restarts it.", code == 0 and "Comment" or "ErrorMsg")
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
  vim.keymap.set("n", ".", function() set_view(nil); ctxs_cursor(current(), true) end, o)
end

local function pane_keys(b)
  nav_keys(b)
  local o = { buffer = b, silent = true, nowait = true }
  vim.keymap.set("n", "n", function() submit("====", 0); M.focus("chat") end, o)
  vim.keymap.set("n", "c", function() submit("===c") end, o)
  vim.keymap.set("n", "x", function() submit("===x") end, o)
  vim.keymap.set("n", "r", function() send({ t = "op", op = "refresh" }) end, o)
  vim.keymap.set("n", "Q", function() M.query() end, o)
  vim.keymap.set("n", "O", function() M.ops(true) end, o)
  vim.keymap.set("n", "/", function()
    vim.ui.input({ prompt = "recall: " }, function(q) if q then submit("===r " .. q) end end)
  end, o)
end

--- an exported file, read-only, in the tab you came from (a new tab when there is none); a big one asks first
local function open_file(path)
  path = tostring(path or "")
  if path == "" then return notify("no file", vim.log.levels.WARN) end
  local size = fn.getfsize(path)
  if size < 0 then return notify("gone: " .. path, vim.log.levels.WARN) end
  local mb = size / 1048576
  if mb > (tonumber(vim.g.kuka_open_max_mb) or 512) then
    local ok = fn.confirm(string.format("%s is %.0f MB: open it in Neovim?", fn.fnamemodify(path, ":t"), mb), "&Yes\n&No", 2)
    if ok ~= 1 then return end
  end
  if not M.back() then vim.cmd("tabnew") end
  vim.cmd("view " .. fn.fnameescape(path))
end

local function doc_cr(key)
  return function()
    local r = row_of(key)
    if not r then return end
    if nn(r.file) then return open_file(r.file) end
    if key == "ctxs" and nn(r.n) then
      set_view(r.n)
      if r.n ~= current() then send({ t = "op", op = "goto", c = r.n }) end
      return M.focus("chat")
    end
    if nn(r.pin) and nn(r.id) then return send({ t = "op", op = "pin", id = r.id, c = shown() ~= 0 and shown() or nil }) end
    if nn(r.i) then send({ t = "op", op = "incident", i = r.i }); return M.focus("chat") end
    if nn(r.r) then return goto_result(r.r) end
    if nn(r.n) then view(r.n) end
  end
end

-- RESOURCES (the schema pane): <CR> pins, o folds; a click on ▸▾ folds, on the name pins
local function schema_act(how)
  local r = row_of("schema")
  if not (r and nn(r.id)) then return end
  local c = shown() ~= 0 and shown() or nil
  if how == "fold" then
    if r.kids then send({ t = "op", op = "fold", id = r.id }) end
  elseif how == "pin" then
    if (r.kind == "conn" or r.kind == "group") and r.kids then return send({ t = "op", op = "fold", id = r.id }) end
    send({ t = "op", op = "pin", id = r.id, c = c })
  elseif how == "describe" then
    send({ t = "op", op = "describe", id = r.id })
  elseif how == "schema" then
    send({ t = "op", op = "schema", conn = r.conn })
  elseif how == "kdescribe" or how == "yaml" then
    if r.kind == "conn" or r.kind == "group" then
      return notify("d / y: on a resource (a pod, a deployment, a node, a namespace …)", vim.log.levels.WARN)
    end
    send({ t = "op", op = "obj", id = r.id, what = how == "yaml" and "yaml" or "describe", c = c })
  elseif how == "profile" then
    send({ t = "op", op = "profile", id = r.id, c = c })
  elseif how == "logs" then
    local ok = { pod = true, deployment = true, statefulset = true, daemonset = true, job = true, cronjob = true, service = true }
    if not ok[r.kind] then return notify("L: logs of a pod or a workload", vim.log.levels.WARN) end
    send({ t = "op", op = "ops_logs", id = r.id, conn = r.conn, c = c })
  elseif how == "backup" then
    if not nn(r.conn) then return notify("no cluster under the cursor", vim.log.levels.WARN) end
    send({ t = "op", op = "backup", conn = r.conn, id = r.kind ~= "conn" and r.kind ~= "group" and r.id or nil, c = c })
  end
end

local function schema_click()
  local r = row_of("schema")
  if not r then return end
  local col = api.nvim_win_get_cursor(S.wins.schema)[2]
  local d = tonumber(r.d) or 0
  if col < d * 2 + 4 then return schema_act("fold") end
  schema_act("pin")
end

-- DATA: the cell under the cursor
local function data_cell()
  local m, row = data_cursor()
  if not m then return end
  local rel = row - m.top
  local view_ = tostring(m.view or "table")
  if nn(m.body) and m.body >= 0 and nn(m.cols) and rel >= m.body and rel < m.body + (m.nrows or 0) then
    local vc = fn.virtcol(".") - 1
    local col = -1
    for j, c in ipairs(m.cols) do
      if vc >= c[1] - 1 and vc < c[2] + 2 then col = j - 1; break end
    end
    return send({ t = "op", op = "cell", c = shown(), r = m.r, row = rel - m.body, col = col })
  end
  -- record / document views: the "── row N" (or doc N) line above, then the field's line
  local buf = S.datas[shown()]
  for i = row, m.top, -1 do
    local l = api.nvim_buf_get_lines(buf, i, i + 1, false)[1] or ""
    local k = l:match("^── row (%d+)") or l:match("^── doc (%d+)")
    if k then
      local col = (view_ == "record" and row > i) and (row - i - 1) or -1
      return send({ t = "op", op = "cell", c = shown(), r = m.r, row = tonumber(k) - 1, col = col })
    end
  end
  if nn(m.query) and m.query ~= "" then float("r" .. tostring(m.r) .. " · command", m.query, query_ft(m.query)) end
end

local function data_jump(delta)
  local ds = S and S.ds[shown()]
  if not (ds and #ds.marks > 0) then return end
  local _, row, i = data_cursor()
  local m = ds.marks[i or 1]
  local target
  if delta > 0 then target = ds.marks[(i or 0) + 1]
  else target = (m and row > m.top) and m or ds.marks[math.max(1, (i or 1) - 1)] end
  if target then
    pcall(api.nvim_win_set_cursor, S.wins.data, { target.top + 1, 0 })
    vim.cmd("normal! zt")
  end
end

local function data_keys(b)
  pane_keys(b)
  local o = { buffer = b, silent = true, nowait = true }
  local function on_mark(f) return function() local m = data_cursor(); if m then f(m) end end end
  vim.keymap.set("n", "]]", function() data_jump(1) end, o)
  vim.keymap.set("n", "[[", function() data_jump(-1) end, o)
  vim.keymap.set("n", "v", on_mark(function(m) send({ t = "op", op = "view_result", c = shown(), r = m.r }) end), o)
  vim.keymap.set("n", "+", on_mark(function(m) send({ t = "op", op = "more", c = shown(), r = m.r }) end), o)
  vim.keymap.set("n", "K", data_cell, o)
  vim.keymap.set("n", "<CR>", data_cell, o)
  vim.keymap.set("n", "yq", on_mark(function(m)
    fn.setreg('"', m.query or ""); fn.setreg("+", m.query or "")
    notify("yanked the command of r" .. tostring(m.r))
  end), o)
  vim.keymap.set("n", "Q", function()
    local m = data_cursor()
    M.query(m and nn(m.query) and m.query ~= "" and ((m.conn and m.conn ~= "" and ("@" .. m.conn .. " ") or "") .. m.query) or nil)
  end, o)
  for key, kind in pairs({ e = "explain", E = "explain", B = "bench", R = "query" }) do
    vim.keymap.set("n", key, on_mark(function(m) send({ t = "op", op = "rerun", c = shown(), r = m.r, kind = kind }) end), o)
  end
  vim.keymap.set("n", "X", on_mark(function(m)
    if m.export == "running" then return notify("r" .. tostring(m.r) .. " is being written") end
    send({ t = "op", op = "export", c = shown(), r = m.r })
  end), o)
  -- gX: the format first (csv for tables, jsonl for objects, raw: the command's output as printed)
  vim.keymap.set("n", "gX", on_mark(function(m)
    if m.export == "running" then return notify("r" .. tostring(m.r) .. " is being written") end
    local fmts = (m.kind == "logs" or m.kind == "text") and { "raw", "csv", "jsonl" } or { "csv", "jsonl", "raw" }
    local c, r = shown(), m.r
    vim.ui.select(fmts, { prompt = "export r" .. tostring(r) .. " as" }, function(f)
      if f then send({ t = "op", op = "export", c = c, r = r, format = f }) end
    end)
  end), o)
  vim.keymap.set("n", "o", on_mark(function(m)
    if nn(m.file) then return open_file(m.file) end
    notify(m.export == "running" and ("r" .. tostring(m.r) .. " is still being written")
      or ("r" .. tostring(m.r) .. " has no file: X writes the whole output to one"))
  end), o)
end

-- OPS: the row under the cursor carries conn (a cluster), id (a pod, a workload, a node: its RESOURCES id), pod
-- ("ns/name"), i (an incident), n (a context), b + file (a backup)
local function ops_act(how)
  local r = row_of("ops")
  if not r then return end
  local c = shown() ~= 0 and shown() or nil
  if how == "open" then
    if nn(r.file) then return open_file(r.file) end
    if nn(r.i) then send({ t = "op", op = "incident", i = r.i }); return M.focus("chat") end
    if nn(r.id) then return send({ t = "op", op = "pin", id = r.id, c = c }) end
    if nn(r.n) then return view(r.n) end
    if nn(r.b) then return notify("b" .. tostring(r.b) .. ": its file is gone", vim.log.levels.WARN) end
    if nn(r.conn) then -- a cluster: its tree in RESOURCES
      local doc = S.docs.schema
      for k, x in pairs(doc and doc.rows or {}) do
        if type(x) == "table" and x.kind == "conn" and x.id == r.conn then
          if valid_win(S.wins.schema) then
            pcall(api.nvim_win_set_cursor, S.wins.schema, { tonumber(k) + 1, 0 })
            api.nvim_set_current_win(S.wins.schema)
          end
          return
        end
      end
      return notify(tostring(r.conn) .. ": not in RESOURCES yet (R reads it)", vim.log.levels.WARN)
    end
    return
  end
  if how == "backup" then
    if not nn(r.conn) then return notify("no cluster on this line", vim.log.levels.WARN) end
    send({ t = "op", op = "backup", conn = r.conn, id = r.id, c = c })
    return M.focus("chat")
  end
  if not (nn(r.id) or nn(r.pod)) then
    return notify(how == "logs" and "no pod or workload on this line" or "no resource on this line", vim.log.levels.WARN)
  end
  send({ t = "op", op = how == "logs" and "ops_logs" or "ops_inspect", id = r.id, pod = r.pod, conn = r.conn, c = c })
  M.focus("chat")
end

--- KUKA's buffer for context n (0: before the first context): a prompt buffer; its console comes from the backend
chat_buf = function(n)
  n = n or 0
  local b = S.chats[n]
  if valid_buf(b) then return b end
  b = api.nvim_create_buf(false, true)
  vim.bo[b].buftype = "prompt"
  vim.bo[b].bufhidden = "hide"
  vim.bo[b].filetype = "kukachat"
  pcall(api.nvim_buf_set_name, b, n == 0 and "kuka://console" or ("kuka://console/c" .. n))
  fn.prompt_setprompt(b, PROMPT)
  fn.prompt_setcallback(b, function(text)
    vim.schedule(function() -- the typed line leaves the buffer: the backend echoes it
      local last = api.nvim_buf_line_count(b)
      for i = last - 1, math.max(1, last - 40), -1 do
        if api.nvim_buf_get_lines(b, i - 1, i, false)[1] == PROMPT .. text then
          api.nvim_buf_set_lines(b, i - 1, i, false, {})
          break
        end
      end
    end)
    submit(text, n)
  end)
  fn.prompt_setinterrupt(b, interrupt)
  nav_keys(b)
  vim.keymap.set("n", "gH", function() -- the whole console, not only its last --console-lines
    if n == 0 or not S.job then return end
    S.cs[n].loading, S.cs[n].queue = true, {}
    send({ t = "op", op = "hist", c = n, all = true })
  end, { buffer = b, silent = true, nowait = true })
  S.chats[n], S.chatn[b] = b, n
  S.cs[n] = { loading = n > 0 and S.job ~= nil, queue = {} }
  if S.cs[n].loading then send({ t = "op", op = "hist", c = n }) end
  return b
end

--- DATA's buffer for context n: every result it returned, loaded from the backend
data_buf = function(n)
  n = n or 0
  local b = S.datas[n]
  if valid_buf(b) then return b end
  b = api.nvim_create_buf(false, true)
  vim.bo[b].bufhidden = "hide"
  vim.bo[b].filetype = "kukadata"
  pcall(api.nvim_buf_set_name, b, n == 0 and "kuka://data" or ("kuka://data/c" .. n))
  api.nvim_buf_set_lines(b, 0, -1, false, { n == 0 and " DATA — results come here (ask kuka, or !<kubectl args> in KUKA: !get pods -A)" or " loading c" .. n .. "'s results…" })
  vim.bo[b].modifiable = false
  data_keys(b)
  S.datas[n], S.datan[b] = b, n
  S.ds[n] = { loading = n > 0 and S.job ~= nil, queue = {}, marks = {}, upto = 0 }
  if S.ds[n].loading then send({ t = "op", op = "data", c = n }) end
  return b
end

local function create_buffers()
  local bufs = {}
  for key, ft in pairs({ log = "kukalog", iface = "kukaiface", card = "kukacard", ctxs = "kukactxs", schema = "kukaschema",
    ops = "kukaops" }) do
    local b = api.nvim_create_buf(false, true)
    vim.bo[b].bufhidden = "hide"
    vim.bo[b].filetype = ft
    vim.bo[b].modifiable = false
    pcall(api.nvim_buf_set_name, b, "kuka://" .. (({ log = "llm", card = "context", ctxs = "contexts", schema = "resources" })[key] or key))
    bufs[key] = b
  end
  nav_keys(bufs.log)
  nav_keys(bufs.iface)
  for _, key in ipairs({ "card", "ctxs" }) do
    pane_keys(bufs[key])
    vim.keymap.set("n", "<CR>", doc_cr(key), { buffer = bufs[key], silent = true, nowait = true })
  end
  -- CONTEXT: m pins a context as a magnet (a neighbour, one pulling) or lets a magnet go
  vim.keymap.set("n", "m", function()
    local r = row_of("card")
    local n = S.card and S.card.c
    if not (r and nn(r.n) and n) or r.n == n then return notify("no context on this line", vim.log.levels.WARN) end
    submit("===mg " .. (r.mag == "magnet" and "- c" or "+ c") .. tostring(r.n), n)
  end, { buffer = bufs.card, silent = true, nowait = true })
  local sb = bufs.schema
  pane_keys(sb)
  local o = { buffer = sb, silent = true, nowait = true }
  vim.keymap.set("n", "<CR>", function() schema_act("pin") end, o)
  vim.keymap.set("n", "o", function() schema_act("fold") end, o)
  vim.keymap.set("n", "za", function() schema_act("fold") end, o)
  vim.keymap.set("n", "K", function() schema_act("describe") end, o)
  vim.keymap.set("n", "d", function() schema_act("kdescribe") end, o)
  vim.keymap.set("n", "y", function() schema_act("yaml") end, o)
  vim.keymap.set("n", "R", function() schema_act("schema") end, o)
  vim.keymap.set("n", "P", function() schema_act("profile") end, o)
  vim.keymap.set("n", "B", function() schema_act("backup") end, o)
  vim.keymap.set("n", "L", function() schema_act("logs") end, o)
  local ob = bufs.ops
  pane_keys(ob)
  local oo = { buffer = ob, silent = true, nowait = true }
  vim.keymap.set("n", "<CR>", function() ops_act("open") end, oo)
  vim.keymap.set("n", "L", function() ops_act("logs") end, oo)
  vim.keymap.set("n", "K", function() ops_act("inspect") end, oo)
  vim.keymap.set("n", "B", function() ops_act("backup") end, oo)
  vim.keymap.set("n", "r", function() send({ t = "op", op = "ops" }) end, oo)
  vim.keymap.set("n", "q", function() M.ops(true) end, oo)
  vim.keymap.set("n", "<LeftRelease>", function() vim.schedule(schema_click) end, o)
  for key, text in pairs({ card = " CONTEXT — waiting for kuka…", ctxs = " CONTEXTS", schema = " RESOURCES — reading the clusters…",
    ops = " OPS — looking at the clusters…" }) do
    vim.bo[bufs[key]].modifiable = true
    api.nvim_buf_set_lines(bufs[key], 0, -1, false, { text })
    vim.bo[bufs[key]].modifiable = false
  end
  -- the COMMAND editor: a normal buffer you write in (a kubectl / helm command, or a manifest)
  local qb = api.nvim_create_buf(false, true)
  vim.bo[qb].bufhidden = "hide"
  vim.bo[qb].filetype = "yaml"
  pcall(api.nvim_buf_set_name, qb, "kuka://command")
  local qo = { buffer = qb, silent = true, nowait = true }
  vim.keymap.set({ "n", "i" }, "<C-s>", function() vim.cmd("stopinsert"); run_query("query") end, qo)
  vim.keymap.set("n", "<CR>", function() run_query("query") end, qo)
  vim.keymap.set("n", "E", function() run_query("explain") end, qo)
  vim.keymap.set("n", "B", function() run_query("bench") end, qo)
  vim.keymap.set("n", "q", close_query, qo)
  vim.keymap.set("n", "<Tab>", function() cycle(1) end, qo)
  vim.keymap.set("n", "<S-Tab>", function() cycle(-1) end, qo)
  bufs.query = qb
  return bufs
end

-- ---------------------------------------------------------------- lifecycle
local function normalize_args(args)
  args = args or vim.g.kuka_args or {}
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
  if ok and type(bus) == "table" and bus.resolve_args then out = bus.resolve_args(out, { by = "kuka" }) end
  return out
end

function M.start(args, opts)
  opts = opts or {}
  if S and S.job then
    if opts.show ~= false then M.toggle() end
    return
  end
  args = normalize_args(args)
  local py = vim.g.kuka_python or (fn.has("win32") == 1 and fn.executable("python") == 1 and "python" or "python3")
  local cmd = { py, "-u", SCRIPT_DIR .. "/kuka.py" }
  vim.list_extend(cmd, args)
  local old = S
  S = { bufs = old and old.bufs or create_buffers(), wins = old and old.wins or {}, tab = old and old.tab, state = {},
    docs = {}, card = {}, ctxs_total = 0, pins = 0, chats = {}, chatn = {}, cs = {}, datas = {}, datan = {}, ds = {},
    query_open = old and old.query_open or false, ops_open = old and old.ops_open or false,
    prev_tab = old and old.prev_tab or api.nvim_get_current_tabpage(), anchor = old and old.anchor or api.nvim_get_current_win() }
  if not in_tab() then S.prev_tab, S.anchor = api.nvim_get_current_tabpage(), api.nvim_get_current_win() end
  local inet_dir = native(vim.g.inet_dir and fn.expand(vim.g.inet_dir) or (fn.fnamemodify(SCRIPT_DIR, ":h") .. "/inet"))
  S.job = fn.jobstart(cmd, { cwd = SCRIPT_DIR, env = { INET_DIR = inet_dir, PYTHONIOENCODING = "utf-8" },
    on_stdout = on_stdout, on_stderr = on_stderr, on_exit = on_exit })
  if S.job <= 0 then
    S.job = nil
    notify("cannot start " .. table.concat(cmd, " "), vim.log.levels.ERROR)
  end
  if old and (old.chats or old.datas) then -- a restart: consoles and results load again from the new backend
    if valid_win(S.wins.chat) then api.nvim_win_set_buf(S.wins.chat, chat_buf(0)) end
    if valid_win(S.wins.data) then api.nvim_win_set_buf(S.wins.data, data_buf(0)) end
    for _, b in pairs(old.chats or {}) do if valid_buf(b) then pcall(api.nvim_buf_delete, b, { force = true }) end end
    for _, b in pairs(old.datas or {}) do if valid_buf(b) then pcall(api.nvim_buf_delete, b, { force = true }) end end
  end
  if S.job and opts.show ~= false then M.show() end
end

local function ensure_started()
  if not (S and S.job) then M.start(nil, { show = false }) end
  return S and S.job
end

function M.ask(text)
  if not ensure_started() then return end
  submit(text)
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
  for _, b in pairs(S.datas or {}) do if valid_buf(b) then pcall(api.nvim_buf_delete, b, { force = true }) end end
  S = nil
end

function M.status() return S and S.job and S.state.net or nil end
function M.running() return S ~= nil and S.job ~= nil end
M._session = function() return S end

local cmd = api.nvim_create_user_command
cmd("Kuka", function(o)
  if #o.fargs > 0 and not (S and S.job) then return M.start(o.fargs) end
  if #o.fargs > 0 then notify("already running (:KukaQuit first)", vim.log.levels.WARN) end
  M.toggle()
end, { nargs = "*", complete = "file", desc = "Start kuka / go to its tab / back" })
cmd("KukaToggle", function() M.toggle() end, { desc = "Go to the kuka tab / back" })
cmd("KukaAsk", function(o) M.ask(o.args) end, { nargs = "+", desc = "Type into kuka: a request, an answer, !<kubectl args>, ===" })
cmd("KukaNew", function(o)
  if o.args ~= "" then return M.ask("==== " .. o.args) end
  if not ensure_started() then return end
  submit("====")
  M.show()
end, { nargs = "*", desc = "A new context (====): with text, or the next line typed in KUKA" })
cmd("KukaContinue", function(o) M.ask(vim.trim("===c " .. o.args)) end, { nargs = "*", desc = "Continue the context (===c)" })
cmd("KukaStop", function() submit("===x") end, { desc = "Stop after this turn (===x)" })
cmd("KukaQuery", function(o)
  if not ensure_started() then return end
  M.query(o.args)
end, { nargs = "*", desc = "The COMMAND editor (with a kubectl / helm command: put in it)" })
cmd("KukaOps", function()
  if not ensure_started() then return end
  M.ops(true)
end, { desc = "The OPS pane: clusters, pods not well, incidents, backups, audit (again: closes it)" })
cmd("KukaQuit", M.quit, { desc = "Stop kuka" })

if vim.g.kuka_toggle_key then
  vim.keymap.set({ "n", "i", "t" }, vim.g.kuka_toggle_key, function()
    if fn.mode() == "t" or fn.mode() == "i" then vim.cmd("stopinsert") end
    M.toggle()
  end, { silent = true, desc = "kuka tab: go / back" })
end

local aug = api.nvim_create_augroup("kuka", { clear = true })
api.nvim_create_autocmd("VimResized", { group = aug, callback = function() if in_tab() then sizes() end end })
api.nvim_create_autocmd("TabEnter", { group = aug, callback = function() if in_tab() then layout() end end })
api.nvim_create_autocmd("TabClosed", { group = aug, callback = function()
  if S and S.tab and not api.nvim_tabpage_is_valid(S.tab) then S.tab, S.wins = nil, {} end
end })
api.nvim_create_autocmd("VimLeavePre", { group = aug, callback = function() if S and S.job then send({ t = "quit" }) end end })
api.nvim_create_autocmd("WinEnter", { group = aug, callback = function()
  if S and in_tab() and api.nvim_get_current_win() ~= S.wins.chat and api.nvim_get_current_win() ~= S.wins.query and fn.mode() == "i" then
    vim.cmd("stopinsert")
  end
end })
api.nvim_create_autocmd("CursorMoved", { group = aug, callback = function(ev)
  if not (S and S.job) then return end
  if ev.buf == S.bufs.ctxs then view_soon()
  elseif S.datan[ev.buf] then refresh_bars() end
end })
api.nvim_create_autocmd("WinClosed", { group = aug, callback = function(ev)
  if not S then return end
  local w = tonumber(ev.match)
  for key, x in pairs(S.wins) do
    if x == w then
      S.wins[key] = nil
      if key == "query" then S.query_open = false end
      if key == "ops" then S.ops_open = false end
    end
  end
end })

package.loaded.kuka = M

-- ---------------------------------------------------------------- Intelligence Network
do
  local dir = vim.g.inet_dir and fn.expand(vim.g.inet_dir) or (fn.fnamemodify(SCRIPT_DIR, ":h") .. "/inet")
  local ok, inet = pcall(function() return package.loaded.inet or dofile(dir .. "/inet.lua") end)
  if ok and type(inet) == "table" then
    inet.register_agent("kuka", {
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

-- `:source kuka.lua` (kuka1) starts kuka and opens its tab, unless g:kuka_no_autostart is set.
if MODNAME == nil and not vim.g.kuka_no_autostart then M.start() end

return M
