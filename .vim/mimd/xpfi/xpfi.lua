-- xpfi.lua: Neovim frontend of xpfi, a free general-purpose agent (requires Neovim >= 0.10).
-- Loaded through ~/echo-home/.vim/mimd/vimpage_xpfi (xpfi1 · xpfik). A clone of dbxa: databases and containers are
-- one special case of its work (SCHEMA, QUERY and OPS come on demand).
--
-- The backend (xpfi.py, same folder) lives at its BASE (memory/xpfi/base: pocket · equipment · navigation). A line
-- typed at base, or an event (a file in events/inbox/), sends it on a JOURNEY: a context c<n> titled with the
-- objective it perceives, a situation, a flat PLAN; each step it delves into is a SUB-CONTEXT c<n>.<k> with a turn
-- quota (extended once at most), evidence files, and a retro (+1 / 0 / -1 and a directive). The context level only
-- sees each step's event, result and retro; Memgraph links the context points for navigation.
--
-- xpfi has its own tab page:
--     ┌─ BASE ⌂ at base ⚑1 ┬─ TAPE c3 · shell · 23 lines ─────────┬─ CONTEXT ◆ c3 free disk space ─ working ┐
--     │ ---- EVENTS ----   │ ╭─  r12  · shell · 59 ms (r12 inverted) │ ---- SITUATION ----                   │
--     │ ⚑ e4 disk 95%      │ │ du -sh ~/* | sort -h               │ ---- PLAN ---- 1/3 · budget 9/14 turns │
--     │ ---- POCKET ----   │ ╰─                                    │ ✔ 1. measure the home folder  DONE +1 │
--     │ ✎ survival.md      │  12G  Library                        │     ↳ 210G in ~/Library … ✎ skip /System│
--     │ ---- EQUIPMENT ----│  …                                   ├─ CONTEXTS xpfi ─────────────────── 3 ┤
--     │ ---- NAVIGATION ---│                                      │ ▶ ▾ c3 free disk space  WORKING 1/3   │
--     │                    │                                      │     ├ c3.1 ✔ measure the home folder  │
--     ├─ XPFI ● c3.2 · turn 3/6 · shell ─ ⚡ :8080 ─┬─ LLM ──────────┬─ IFACE ─────────────┤
--     │ c3's console: picks, ┌─ c3.2 … └─ retro, the answer │ the stream     │ (while joined)      │
--     └──────────────────────────────────────────────┴───────────────┴─────────────────────┘
--   SCHEMA (S, on demand, under BASE) · QUERY (Q, under TAPE) · OPS (O, under TAPE): the database side (dbxa's).
--
-- One context at a time in XPFI, TAPE and CONTEXT: the current one, or the one under CONTEXTS' cursor. BASE has a
-- conversation of its own (gb, or a click on BASE): a line typed there launches a new journey. A context's console
-- (↪ c3 on INPUT) steers that context only. A new journey's plan and its turn estimate come to you first: y / y 20 / n /
-- your words (60 s, counted down in XPFI's header; then the plan waits). No floats: a cell in full shows in XPFI.
--
--   :Xpfi [args]        start / go to the xpfi tab / back to your tab (xpfi1, xpfik; backend args from g:xpfi_args)
--   :XpfiAsk <text>     type into the console shown · :XpfiNew <text> a new journey (==== at base) · :XpfiContinue [text]
--   (===c) · :XpfiStop (===x) · :XpfiBase the base conversation · :XpfiSchema · :XpfiQuery [query] · :XpfiOps · :XpfiQuit
--   :InetJoin xpfi / :InetLeave xpfi
--
-- Options: g:xpfi_python, g:xpfi_args (list), g:xpfi_bottom_height (rows or a fraction; 0.32),
--          g:xpfi_base_width (0.22), g:xpfi_schema_height (rows or a fraction of the left column; 0.5),
--          g:xpfi_card_width (1/3), g:xpfi_llm_width (0.32), g:xpfi_iface_width (0.24), g:xpfi_ctxs_height,
--          g:xpfi_query_height (8), g:xpfi_ops_height (14), g:xpfi_toggle_key, g:xpfi_no_autostart,
--          g:xpfi_input_max (INPUT grows to 8 rows), g:xpfi_history_file (stdpath("data")/xpfi_history).
-- INPUT, under XPFI's console: a normal buffer you write in. <CR> sends it all (insert or normal mode) · <C-j> a new
--        line · <Up>/<Down> a screen row, and past its first / last row the previous / next entry of the history.
-- In the tab: <Tab>/<S-Tab> next/previous pane · q back to your tab · i the input · <C-c> stop after this turn ·
--        . back to the current context · gb the base conversation · S SCHEMA · Q QUERY · O OPS.
-- Panes: n the base conversation (a new journey) · c resume · x stop · / recall · r redraw.
--   BASE      <CR> on an event: dispatch it · D: drop it · on a pocket note, a document, a trail: edit it (your tab)
--             · on a tool: what it is · on a database: SCHEMA · a: a new pocket note
--   CONTEXT   <CR> on a plan item: its sub-context in the console · d: delve into it next · gu: give up the step at
--             work · on evidence: open the file · on a neighbour or a magnet: show it · m: magnet in / out
--   CONTEXTS  a flat list of journeys; o / za opens or closes a context's sub-contexts · the cursor shows that
--             context · <CR> its console (on a sub-context: there in the console); a journey at work is never cut
--   TAPE      ]] [[ next / previous output · v another view · + more rows · K / <CR> the cell in full (XPFI) · yq yank the
--             command or query · e / E / B / R the database keys · X write it whole · gX the format · o its file
--   XPFI      gH the whole console
--   SCHEMA    (S) <CR> pin · o fold · K what it is · R schema again · P profile · B back up · L logs
--   OPS       (O) <CR> pin a container / an incident's context / a backup's file · L logs · K inspect · B back up
-- Edge chips: CONTEXTS  IDLE · WORKING · WAITING · PAUSED · DONE (steps done / all); a sub-context: its outcome and
--             RETRO ±1 · CONTEXT's PLAN: TURN t/q (at work) or the outcome with turns used / quota, RETRO ±1.

local MODNAME = ...

do -- sourced again: a running xpfi keeps its session (only its tab is shown); a stopped one gives way to this load
  local old = package.loaded.xpfi
  if MODNAME == nil and type(old) == "table" then
    if type(old.running) == "function" and old.running() then
      if not vim.g.xpfi_no_autostart then old.show() end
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
local NS = api.nvim_create_namespace("xpfi")
local NS_DOC = api.nvim_create_namespace("xpfi_doc")
local NS_DATA = api.nvim_create_namespace("xpfi_data")
--- the prompt chip says where a line goes: at base it launches a journey, in a context's console it steers that context
local function prompt_chip(n) return (n == 0 or n == nil) and " ⌂ BASE " or (" ↪ c" .. tostring(n) .. " ") end
local BOTTOM = { "chat", "log", "iface" }
local BADGE = { chat = "XPFI", log = "LLM", iface = "IFACE" }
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
    Base = { bar = "#e4e6cc", fg = "#2f3512", badge = "#6b7a1e", on = "#fbf1c7", cbar = 187, cfg = 58, cb = 64, con = 230,
      mid = "#bcc58a", mfg = "#20250a", cmid = 143, cmfg = 58 },
    Cop = { bar = "#252914", fg = "#e2e6c4", badge = "#b8c46a", on = "#1d2108", cbar = 235, cfg = 187, cb = 143, con = 234,
      mid = "#5a6230", mfg = "#f2f4e0", cmid = 58, cmfg = 230 },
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
    Base = { bar = "#2f331c", fg = "#e6e9c8", badge = "#b8c46a", on = "#1d2021", cbar = 58, cfg = 230, cb = 143, con = 234,
      mid = "#5a6230", mfg = "#f2f4e0", cmid = 58, cmfg = 230 },
    Cop = { bar = "#15170b", fg = "#dfe3bf", badge = "#9aa653", on = "#141609", cbar = 233, cfg = 187, cb = 107, con = 233,
      mid = "#454c24", mfg = "#eef0da", cmid = 58, cmfg = 230 },
  }
  local function dark(p)
    if light then return { bg = p.fg, fg = p.bar, bold = true, ctermbg = p.cfg, ctermfg = p.cbar, cterm = { bold = true } } end
    return { bg = p.on, fg = p.badge, bold = true, ctermbg = p.con, ctermfg = p.cb, cterm = { bold = true } }
  end
  for name, p in pairs(P) do
    d("Xpfi" .. name .. "Bar", { bg = p.bar, fg = p.fg, ctermbg = p.cbar, ctermfg = p.cfg })
    d("Xpfi" .. name .. "Badge", { bg = p.badge, fg = p.on, bold = true, ctermbg = p.cb, ctermfg = p.con, cterm = { bold = true } })
    d("Xpfi" .. name .. "Dark", dark(p))
    if p.mid then
      d("Xpfi" .. name .. "Mid", { bg = p.mid, fg = p.mfg, bold = true, ctermbg = p.cmid, ctermfg = p.cmfg, cterm = { bold = true } })
    end
  end
  d("XpfiPrompt", dark(P.Main)) -- the prompt at XPFI's input line: one chip, XPFI's Dark
  d("XpfiPromptAsk", dark(P.Ask)) -- … while xpfi waits for an answer (a question, an approval)
  d("XpfiPromptObj", dark(P.Ctx)) -- … after ====: the next line is the new context's goal
  d("XpfiPromptOld", dark(P.List)) -- … under another context's console: the line continues THAT context
  d("XpfiPromptBase", dark(P.Base)) -- … at base: the casual conversation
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
  -- the console: text colours only, no background on any line (but xpfi's answers, above: a background only)
  t("XpfiTitle", C.cyan, 31, "bold")
  t("XpfiTurn", C.grey, 246)
  t("XpfiAct", C.blue, 24)
  t("XpfiReason", C.grey, 246, "italic")
  t("XpfiOk", C.green, 100)
  t("XpfiErr", C.red, 124)
  t("XpfiWarn", C.yellow, 136)
  t("XpfiSay", C.magenta, 132)
  t("XpfiObj", C.orange, 130, "bold")
  t("XpfiAsk", C.purple, 96, "bold")
  t("XpfiDone", C.green, 100, "bold")
  d("XpfiDim", { link = "Comment" })
  -- xpfi's answers: their text as before, on a background to the window's edge (user, 2026-12-10): a journey's in
  -- XPFI's blue, the base chat's in BASE's olive
  d("XpfiAns", light and { bg = "#e1ecf4", ctermbg = 189 } or { bg = "#1b2a3c", ctermbg = 236 })
  d("XpfiBAns", light and { bg = "#e8ebd0", ctermbg = 230 } or { bg = "#252914", ctermbg = 235 })
  d("XpfiInput", {}) -- the other lines of a several-line input: as typed text
  t("XpfiMove", C.cyan, 31)
  t("XpfiUser", C.fg, fg, "bold")
  t("XpfiThink", light and "#8a8a7a" or "#7c7a70", 244, "italic")
  -- documents (CONTEXT, CONTEXTS, SCHEMA)
  t("XpfiSection", C.orange, 130, "bold")
  t("XpfiLabel", C.grey, 246, "bold")
  t("XpfiCtxN", C.blue, 24, "bold")
  t("XpfiName", C.fg, fg, "bold")
  t("XpfiCur", C.orange, 130, "bold")
  t("XpfiFile", C.aqua, 29, "underline")
  t("XpfiExport", C.green, 100, "bold")
  t("XpfiPin", C.orange, 166, "bold")
  t("XpfiPinned", C.orange, 166, "bold")
  t("XpfiTouched", C.teal, 30)
  t("XpfiFold", C.grey, 246)
  t("XpfiSConn", C.navy, 25, "bold")
  t("XpfiSDb", C.purple, 96, "bold")
  t("XpfiSGroup", C.purple, 96)
  t("XpfiSTable", C.teal, 30, "bold")
  t("XpfiSView", C.cyan, 31)
  t("XpfiSCol", C.fg, fg)
  t("XpfiSIndex", C.yellow, 136)
  t("XpfiInsight", C.brown, 130, "italic")
  t("XpfiMagnet", light and "#6a3fb5" or "#c6a6ff", light and 97 or 183, "bold")
  -- TAPE: result blocks
  t("XpfiBoxEdge", C.navy, 25)
  t("XpfiRid", C.blue, 24, "bold")
  d("XpfiRTag", { fg = C.blue, ctermfg = 24, reverse = true, bold = true, cterm = { reverse = true, bold = true } })
  t("XpfiRes", C.green, 100, "bold")
  -- COP: BASE's olive, darker (a screen); its text colours are made for that background, in both modes
  d("XpfiCopNormal", light and { bg = "#30351c", fg = "#e2e6c4", ctermbg = 236, ctermfg = 187 }
    or { bg = "#181b0d", fg = "#d8dcb8", ctermbg = 233, ctermfg = 187 })
  d("XpfiCopCursor", light and { bg = "#424a27", ctermbg = 238 } or { bg = "#282d15", ctermbg = 235 })
  -- INPUT (PROMPT!A): a dark background in the colours of where it sends (user, 2026-12-11): at base BASE's olive
  -- (COP's shade), in a context XPFI's blue; its text light on it, in both modes
  d("XpfiInputBase", light and { bg = "#30351c", fg = "#e2e6c4", ctermbg = 236, ctermfg = 187 }
    or { bg = "#181b0d", fg = "#d8dcb8", ctermbg = 233, ctermfg = 187 })
  d("XpfiInputMain", light and { bg = "#1d3044", fg = "#dde9f3", ctermbg = 236, ctermfg = 189 }
    or { bg = "#111c29", fg = "#d3e3f5", ctermbg = 233, ctermfg = 189 })
  local function cop(name, col, cterm, style) t("XpfiCop" .. name, col, cterm, style) end
  cop("Head", "#dbe486", 186, "bold")
  cop("Sec", "#b8c46a", 143, "bold")
  cop("Key", "#a9c27a", 107)
  cop("Text", light and "#e2e6c4" or "#d8dcb8", 187)
  cop("Dim", "#949b74", 101)
  cop("Time", "#80895c", 101)
  cop("Ok", "#a3d48e", 114)
  cop("Warn", "#f0c674", 222)
  cop("Err", "#f39a80", 209)
  cop("User", "#9dcbe9", 117, "bold")
  t("XpfiConnName", C.navy, 25, "bold")
  t("XpfiKind", C.purple, 96, "bold")
  t("XpfiWhen", C.grey, 246)
  t("XpfiMeta", C.teal, 30)
  t("XpfiQuery", C.brown, 94)
  t("XpfiRule", light and "#b8b0a0" or "#5a554e", 249)
  t("XpfiNull", light and "#b0a898" or "#6a655e", 248, "italic")
  t("XpfiKey", C.navy, 25, "bold")
  t("XpfiStr", C.green, 100)
  t("XpfiPunct", C.grey, 246)
  t("XpfiLabel", C.grey, 246, "bold")
  t("XpfiRel", C.purple, 96)
  t("XpfiBar", C.teal, 30)
  t("XpfiBarHead", C.teal, 30, "bold")
  t("XpfiTNum", C.blue, 24, "bold") -- column headers, tinted by type
  t("XpfiTText", C.fg, fg, "bold")
  t("XpfiTTime", C.purple, 96, "bold")
  t("XpfiTBool", C.green, 100, "bold")
  t("XpfiTJson", C.brown, 94, "bold")
  t("XpfiTId", C.grey, 246, "bold")
  t("XpfiVNum", C.blue, 24)
  t("XpfiVId", C.grey, 246)
  t("XpfiVTime", C.purple, 96)
  t("XpfiVJson", C.brown, 94)
  t("XpfiVTrue", C.green, 100)
  t("XpfiVFalse", C.red, 124)
  t("XpfiPlanOp", C.fg, fg, "bold")
  t("XpfiPlanCool", C.teal, 30)
  t("XpfiPlanWarm", C.yellow, 136)
  t("XpfiPlanHot", C.red, 124, "bold")
  -- OPS: containers, incidents; container logs in TAPE
  t("XpfiUp", C.green, 100, "bold")
  t("XpfiDown", C.red, 124, "bold")
  t("XpfiIncident", C.red, 124, "bold")
  t("XpfiSev1", C.red, 124, "bold")
  t("XpfiSev2", C.orange, 166, "bold")
  t("XpfiSev3", C.yellow, 136)
  t("XpfiLogErr", C.red, 124)
  t("XpfiLogWarn", C.yellow, 136)
  t("XpfiLogTime", C.grey, 246)
  -- heat: a numeric column's low → high values (text colours: cool → hot)
  local heat = light and { "#4f7a9a", "#2a7d6e", "#79740e", "#b56514", "#9d0006" }
    or { "#7aa7d6", "#6fc2b0", "#b8bb26", "#fe8019", "#fb4934" }
  local cheat = { 67, 30, 100, 130, 124 }
  for i = 1, 5 do t("XpfiHeat" .. i, heat[i], cheat[i], i == 5 and "bold" or nil) end
  -- edge chips: a dark background and a bright text per state (any theme); the value in the same colours inverted
  for name, c in pairs({
    Up = { "#1f3d1f", "#b8f56a", 22, 154 }, Run = { "#102f45", "#7fd4ff", 24, 117 },
    Ask = { "#3d1838", "#f59ad8", 53, 212 }, Warn = { "#4a2a0a", "#ffaf5f", 94, 215 },
    Bad = { "#4a1414", "#ff6b6b", 52, 203 }, Old = { "#303030", "#bcbcbc", 236, 250 },
    Mag = { "#2e1f4d", "#c6a6ff", 54, 183 },
  }) do
    d("XpfiEdge" .. name, { bg = c[1], fg = c[2], bold = true, ctermbg = c[3], ctermfg = c[4], cterm = { bold = true } })
    d("XpfiEdge" .. name .. "Inv", { bg = c[2], fg = c[1], bold = true, ctermbg = c[4], ctermfg = c[3], cterm = { bold = true } })
  end
end
set_hl()
api.nvim_create_autocmd("ColorScheme", { callback = set_hl })

local function valid_win(w) return w and api.nvim_win_is_valid(w) end
local function valid_buf(b) return b and api.nvim_buf_is_valid(b) end
local function nn(v) return v ~= nil and v ~= vim.NIL end

local function notify(msg, level) vim.notify("xpfi: " .. msg, level or vim.log.levels.INFO) end
local function send(msg)
  if S and S.job then fn.chansend(S.job, vim.json.encode(msg) .. "\n") end
end
local function esc(s) return (tostring(s or ""):gsub("%%", "%%%%")) end
local function in_tab() return S ~= nil and S.tab ~= nil and api.nvim_tabpage_is_valid(S.tab) and api.nvim_get_current_tabpage() == S.tab end
local function win_in_tab(w) return valid_win(w) and S.tab ~= nil and api.nvim_win_get_tabpage(w) == S.tab end

local function current() return S and S.state and nn(S.state.current) and S.state.current or nil end
--- the context XPFI, TAPE and CONTEXT show (0: none yet)
local function shown()
  if not S then return 0 end
  return S.sview or current() or 0
end
local function chat_color() return shown() == 0 and "Base" or COLOR.chat end -- XPFI at base: BASE's colours

--- INPUT: its header and its dark background, both in the colours of where it sends (BASE's or XPFI's); the
--- header's tail stretches in PROMPT!A's badge colour (user, 2026-12-11)
local function input_hl(w)
  local color = chat_color()
  local g = color == "Base" and "XpfiInputBase" or "XpfiInputMain"
  vim.wo[w].winhighlight = ("WinBar:Xpfi%sBadge,WinBarNC:Xpfi%sBadge,"):gsub("%%s", color)
    .. ("Normal:%s,NormalNC:%s,EndOfBuffer:%s,NonText:%s"):gsub("%%s", g)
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

-- ---------------------------------------------------------------- XPFI: one console per context
--- an answer's line: its background to the window's edge (wrapped rows too), its text coloured as before
--- (the heading XpfiDone, the lines XpfiSay)
local ANSWER = { XpfiAns = { "XpfiAns", "XpfiSay" }, XpfiAnsHead = { "XpfiAns", "XpfiDone" },
  XpfiBAns = { "XpfiBAns", "XpfiSay" }, XpfiBAnsHead = { "XpfiBAns", "XpfiDone" } }
local function answer_line(buf, ns, row, text, group)
  local bg, fg = unpack(ANSWER[group])
  pcall(api.nvim_buf_set_extmark, buf, ns, row, 0, { line_hl_group = bg, priority = 40 })
  pcall(api.nvim_buf_set_extmark, buf, ns, row, 0, { end_col = #text, hl_group = fg, priority = 60 })
end

local function put_lines(buf, ns, at, lines, hls, replace_to)
  api.nvim_buf_set_lines(buf, at, replace_to or at, false, lines)
  for _, h in ipairs(hls or {}) do
    if ANSWER[h[4]] then
      answer_line(buf, ns, at + h[1], lines[h[1] + 1] or "", h[4])
    else
      pcall(api.nvim_buf_set_extmark, buf, ns, at + h[1], h[2], { end_col = h[3], hl_group = h[4], priority = 60 })
    end
  end
end

--- the console is a read-only log (you type in INPUT, under it): lines go after its last one
local function chat_put(buf, lines, hls, whole)
  local at, to = api.nvim_buf_line_count(buf), nil
  if whole or (at == 1 and api.nvim_buf_get_lines(buf, 0, 1, false)[1] == "") then
    at, to = 0, -1
    api.nvim_buf_clear_namespace(buf, NS, 0, -1)
  end
  vim.bo[buf].modifiable = true
  put_lines(buf, NS, at, lines, hls, to)
  vim.bo[buf].modifiable = false
end

local function chat_render(n, msg)
  local buf = S.chats[n]
  if not valid_buf(buf) then return end
  local lines, hls = {}, {}
  for i, ln in ipairs(vim.split(tostring(msg.text or ""), "\n", { plain = true })) do
    lines[i] = ln
    if nn(msg.hl) and #ln > 0 then hls[#hls + 1] = { i - 1, 0, #ln, msg.hl } end
  end
  chat_put(buf, lines, hls)
  scroll_to_end(buf)
end

local function on_hist(msg)
  local n = msg.c
  local buf, cs = S.chats[n], S.cs[n]
  if not (valid_buf(buf) and cs and cs.loading) then return end
  chat_put(buf, msg.lines or {}, msg.hls or {}, true) -- the whole console up to msg.upto (gH: all of it)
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

--- a console line: to its context's console (msg.c; none: the console XPFI shows now)
local function route(msg)
  local n = nn(msg.c) and msg.c or shown()
  local buf, cs = S.chats[n], S.cs[n]
  if not (valid_buf(buf) and cs) then return end -- not opened yet: its history comes when it is
  if cs.loading then cs.queue[#cs.queue + 1] = msg; return end
  chat_render(n, msg)
end

local chat_buf, data_buf -- (below: they need the keys)
local input_rows, prompt_hl -- (below: INPUT, the input's colours)
local refresh_bars -- (below: the headers)

local function chat_note(text, hl)
  if not S then return end
  route({ t = "w", text = text, hl = hl })
end

-- ---------------------------------------------------------------- TAPE: every result of a context, as blocks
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

--- the result block under TAPE's cursor (and the cursor row, 0-based)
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
  local work = nil
  if cy and nn(cy.sid) and cy.sid ~= "" then
    work = "● " .. tostring(cy.sid) .. " · turn " .. tostring(cy.turn) .. "/" .. tostring(cy.turns)
      .. ((nn(cy.act) and cy.act ~= "") and (" · " .. cy.act) or "")
  elseif cy then
    work = "● c" .. tostring(cy.n) .. " · " .. ((cy.level == "pick") and ("pick " .. tostring(cy.turn)) or tostring(cy.act or "…"))
      .. (nn(cy.budget) and (" · " .. tostring(cy.budget) .. " turns") or "")
  end
  if work and nn(st.dispatch) then -- a scheduler's LLM at one of its components
    work = "⇄ c" .. tostring(st.dispatch.s) .. " › " .. work
  end
  if n ~= 0 and n ~= cur then
    mid = "◇ c" .. n .. " · " .. tostring(ctx_status(n) or "?") .. " · history"
    if nn(st.pending) then rest[#rest + 1] = "❓ c" .. tostring(st.pending.c or cur) .. " waits for you"
      .. (S.pdl and (" · " .. math.max(0, S.pdl - os.time()) .. " s") or "")
    elseif work then rest[#rest + 1] = work end
  elseif nn(st.pending) then
    local left = S.pdl and math.max(0, S.pdl - os.time()) or nil
    local k = st.pending.kind
    mid = (k == "plan" and "❓ approve the plan · y / n / words") or (k == "extend" and "❓ more turns? y / n")
      or (k == "approve" and "❓ y/n/a") or (k == "input" and "⌨ its command asks · type the answer · ^D: EOF")
      or (k == "secret" and "🔒 its command asks a secret · i: hidden input")
      or (k == "handoff" and "📜 run the script yourself · y done / r / n") or "❓ answer"
    if left then mid = mid .. " · " .. left .. " s" end
  elseif st.awaiting then
    mid = "◆ new context"
  elseif work then
    mid = work
  elseif st.busy then
    mid = "● starting"
  else
    mid = S and S.job and (n == 0 and "⌂ base · chat with xpfi · ==== <goal> a journey" or "○ idle") or "✖ stopped"
  end
  local bs = type(st.base) == "table" and st.base or {}
  if n == 0 and S and S.job and not nn(st.pending) then -- at base: the casual chat first, a journey at work beside it
    if bs.busy then
      if work then rest[#rest + 1] = work end
      mid = "⌂ xpfi at work" .. (type(bs.turn) == "table" and (" · turn " .. tostring(bs.turn[1]) .. "/" .. tostring(bs.turn[2])) or "")
    elseif nn(bs.suggest) then
      if work then rest[#rest + 1] = work end
      mid = "⤴ a journey? ==== or y · " .. short(tostring(bs.suggest), 50)
    end
  end
  if cy and nn(cy.streaming) and cy.streaming ~= "" then
    rest[#rest + 1] = (cy.streaming == "think" and "💭 " or "✍ ") .. kchars(cy.chars)
  end
  if st.dbusy then rest[#rest + 1] = "⛁ running a query" end
  local ops = type(st.ops) == "table" and st.ops or {}
  if (tonumber(ops.incidents) or 0) > 0 then
    rest[#rest + 1] = "⚠ " .. ops.incidents .. (ops.incidents == 1 and " incident" or " incidents")
  end
  if (tonumber(ops.down) or 0) > 0 then rest[#rest + 1] = "✘ " .. ops.down .. " down" end
  if (st.jobs or 0) > 0 then rest[#rest + 1] = st.jobs .. " queued" end
  if (tonumber(st.events) or 0) > 0 then rest[#rest + 1] = "⚑ " .. st.events .. " events" end
  if st.auto_yes then rest[#rest + 1] = "AUTO-YES" end
  if not joined() then rest[#rest + 1] = "🌐 off" end
  return { { mid, "Mid" }, { power_text(), "Dark" }, { table.concat(rest, " · "), "Bar", true } }
end

local function llm_chips()
  local st = S and S.state or {}
  local l = type(st.llm) == "table" and st.llm or {}
  if not l.up then return { { "no LLM answers on :" .. tostring(l.port or "?") .. " (! queries and === commands work)", "Mid", true } } end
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
  return "%#Xpfi" .. color .. "Badge# " .. esc(badge) .. " %#Xpfi" .. color .. "Bar# " .. esc(fit(text, math.max(1, room)))
end

local function chips(color, badge, parts, w)
  local head = " " .. badge .. " "
  local fixed = fn.strdisplaywidth(head)
  for _, p in ipairs(parts) do
    if p[1] ~= "" and not p[3] then fixed = fixed + fn.strdisplaywidth(" " .. p[1] .. " ") end
  end
  local out, last = { "%#Xpfi" .. color .. "Badge#" .. esc(head) }, "Badge"
  for _, p in ipairs(parts) do
    if p[1] ~= "" then
      local text = p[3] and fit(p[1], math.max(1, api.nvim_win_get_width(w) - fixed - 2)) or p[1]
      out[#out + 1] = "%#Xpfi" .. color .. p[2] .. "# " .. esc(text) .. " "
      last = p[2]
    end
  end
  if last ~= "Bar" then out[#out + 1] = "%#Xpfi" .. color .. "Bar#" end
  return table.concat(out)
end

local function engine_of_ctx()
  local c = S and S.card or {}
  local cs = nn(c.conn) and conn_state(c.conn) or nil
  if cs then return cs.engine, cs.name end
  local conns = S and S.state and S.state.conns or {}
  if #conns == 1 then return conns[1].engine, conns[1].name end
  return nil, nil
end

refresh_bars = function()
  if not S then return end
  for _, key in ipairs(BOTTOM) do
    local w = S.wins[key]
    if valid_win(w) then
      local color = key == "chat" and chat_color() or COLOR[key]
      vim.wo[w].winbar = CHIPS[key] and chips(color, BADGE[key], CHIPS[key](), w) or bar(color, BADGE[key], net_status(), w)
      if key == "chat" then vim.wo[w].winhighlight = ("WinBar:Xpfi%sBar,WinBarNC:Xpfi%sBar"):gsub("%%s", color) end
    end
  end
  local st = S.state or {}
  local w = S.wins.input
  if valid_win(w) then
    local n, color = shown(), chat_color() -- PROMPT!A, then the context it sends to (in its state's colours)
    vim.wo[w].winbar = "%#Xpfi" .. color .. "Badge# PROMPT!A %#" .. prompt_hl(n) .. "#" .. esc(prompt_chip(n))
      .. "%#Xpfi" .. color .. "Badge#"
    input_hl(w)
  end
  w = S.wins.card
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
  w = S.wins.base
  if valid_win(w) then
    local cy = nn(st.cyc) and st.cyc or nil
    local at = (cy and nn(cy.sid) and cy.sid ~= "") and ("▶ " .. cy.sid .. " · turn " .. tostring(cy.turn) .. "/" .. tostring(cy.turns))
      or (cy and ("▶ c" .. tostring(cy.n))) or (nn(st.pending) and "❓ waits for you") or "⌂ at base"
    local ev = tonumber(st.events) or 0
    vim.wo[w].winbar = chips("Base", "BASE", { { at, "Mid", true }, { ev > 0 and ("⚑ " .. ev) or "", "Dark" } }, w)
  end
  w = S.wins.ctxs
  if valid_win(w) then
    vim.wo[w].winbar = chips("List", "CONTEXTS", { { tostring(st.space or ""), "Mid", true }, { tostring(S.ctxs_total or 0), "Dark" } }, w)
  end
  w = S.wins.schema
  if valid_win(w) then
    local parts = {}
    for _, c in ipairs(st.conns or {}) do
      parts[#parts + 1] = tostring(c.name) .. (c.status == "up" and " ●" or c.status == "down" and " ✘" or " …")
    end
    vim.wo[w].winbar = chips("Schema", "SCHEMA", {
      { #parts > 0 and table.concat(parts, "  ") or "no connections", "Mid", true },
      { tostring(S.pins or 0) .. " pinned", "Dark" },
    }, w)
  end
  w = S.wins.data
  if valid_win(w) and valid_buf(S.bufs.cop) and api.nvim_win_get_buf(w) == S.bufs.cop then
    local cd = S.docs.cop or {}
    local unseen = tonumber(cd.unseen) or 0
    local cn = type(cd.counts) == "table" and cd.counts or nil
    vim.wo[w].winbar = chips("Cop", "COP", {
      { cd.mode == "file" and ("◈ " .. tostring(cd.title or "")) or cd.mode == "ops" and ("◉ " .. tostring(cd.title or "CTX_Ops"))
        or "◉ live · the base", "Mid", true },
      { cn and ("▶ " .. tostring(cn[1]) .. " · ⏳ " .. tostring(cn[2]) .. " · ❓ " .. tostring(cn[3])) or "", "Dark" },
      { unseen > 0 and ("● " .. unseen .. " new") or "", "Dark" },
    }, w)
  elseif valid_win(w) then
    local n = shown()
    local ds = S.ds[n]
    local m = (api.nvim_win_get_buf(w) == S.datas[n]) and data_cursor() or nil
    local what = m and ("r" .. tostring(m.r) .. " · " .. tostring(m.conn or "") .. " · " .. tostring(m.what or m.kind)
      .. (nn(m.rows) and (" · " .. tostring(m.rows) .. " rows") or "") .. (nn(m.ms) and (" · " .. fmt_ms(m.ms)) or "")
      .. ((nn(m.view) and m.view ~= "table" and m.view ~= "") and (" · " .. m.view) or "")
      .. (nn(m.file) and " · ⇩ file" or m.export == "running" and " · ⇩ writing" or "")) or "no results yet"
    local nx = tonumber(st.exports) or 0
    vim.wo[w].winbar = chips("Data", "TAPE", { -- (palette "Data": TAPE's colours)
      { (n ~= 0 and ("c" .. n .. " · ") or "") .. what, "Mid", true },
      { tostring(ds and #ds.marks or 0) .. " results" .. (nx > 0 and (" · ⇩ " .. nx .. " exporting") or ""), "Dark" },
    }, w)
  end
  w = S.wins.ops
  if valid_win(w) then
    local o = type(st.ops) == "table" and st.ops or {}
    local eng = nn(o.engine) and tostring(o.engine) or "container engine"
    local host = o.up == nil and "…" or not o.up and ("no " .. eng) or (eng .. " " .. tostring(o.version or "")
      .. " · " .. tostring(o.containers or 0) .. " containers"
      .. ((tonumber(o.monitor) or 0) > 0 and (" · every " .. tostring(o.monitor) .. " s") or " · monitor off"))
    local inc, down = tonumber(o.incidents) or 0, tonumber(o.down) or 0
    vim.wo[w].winbar = chips("Ops", "OPS", {
      { host, "Mid", true },
      { inc > 0 and ("⚠ " .. inc .. (inc == 1 and " incident" or " incidents")) or "✔ no incidents", "Dark" },
      { down > 0 and ("✘ " .. down .. " down") or "", "Dark" },
    }, w)
  end
  w = S.wins.query
  if valid_win(w) then
    local eng, name = engine_of_ctx()
    vim.wo[w].winbar = chips("Query", "QUERY", {
      { (shown() ~= 0 and ("c" .. shown() .. " → ") or "") .. (name or "which connection? @conn on the first line"), "Mid", true },
      { tostring(eng or ""), "Dark" },
    }, w)
  end
end

-- ---------------------------------------------------------------- the input
prompt_hl = function(n)
  local st = S and S.state or {}
  n = n or 0
  local cur = current() or 0
  local live = n == 0 or n == cur
  if nn(st.pending) and live then return "XpfiPromptAsk" end
  if n == 0 then return "XpfiPromptBase" end
  if st.awaiting and live then return "XpfiPromptObj" end
  if not live then return "XpfiPromptOld" end
  return "XpfiPrompt"
end


local function submit(text, n)
  text = vim.trim(text or "")
  if text == "" then return end
  if not (S and S.job) then return notify("not running (:Xpfi)", vim.log.levels.WARN) end
  if n == nil then n = shown() end
  local cwd = fn.getcwd()
  if valid_win(S.anchor) then
    local tw = fn.win_id2tabwin(S.anchor)
    if tw[1] > 0 then cwd = fn.getcwd(tw[2], tw[1]) end
  end
  send({ t = "input", text = text, c = n, cwd = cwd })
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
  vim.wo[w].winhighlight = ("WinBar:Xpfi%sBar,WinBarNC:Xpfi%sBar"):gsub("%%s", chat_color())
end

--- COP: the common operating picture of the base, in TAPE's window while XPFI shows the base
local function cop_opts(w)
  local nowrap = S and S.docs and S.docs.cop and S.docs.cop.nowrap == true -- CTX_Ops: one line per context, never wrapped
  pane_opts(w, not nowrap)
  vim.wo[w].sidescrolloff = 4
  vim.wo[w].cursorline = true
  vim.wo[w].linebreak, vim.wo[w].breakindent, vim.wo[w].breakindentopt = true, true, "shift:9"
  vim.wo[w].winhighlight = "Normal:XpfiCopNormal,NormalNC:XpfiCopNormal,EndOfBuffer:XpfiCopNormal,"
    .. "CursorLine:XpfiCopCursor,WinBar:XpfiCopBar,WinBarNC:XpfiCopBar"
end

local function data_opts(w)
  pane_opts(w, false) -- tables keep their columns: scroll sideways (zl / zh)
  vim.wo[w].cursorline = true
  vim.wo[w].sidescrolloff = 4
  vim.wo[w].winhighlight = "WinBar:XpfiDataBar,WinBarNC:XpfiDataBar,CursorLine:CursorLine"
end

local function frac(v, default, whole)
  local x = tonumber(v) or default
  return x < 1 and math.floor(whole * x) or math.floor(x)
end

local function sizes()
  if not (S and in_tab()) then return end
  local avail = vim.o.lines - vim.o.cmdheight - 1
  local h = math.max(6, math.min(frac(vim.g.xpfi_bottom_height, 0.32, avail), avail - 12))
  local cols = vim.o.columns
  local iw = S.wins.input
  local ih = valid_win(iw) and (input_rows() + 1) or 0 -- INPUT: its text (and its header), under the console
  if ih > 0 then vim.wo[iw].winfixheight = false end
  for _, key in ipairs(BOTTOM) do
    local w = S.wins[key]
    if valid_win(w) then
      vim.wo[w].winfixheight = false
      pcall(api.nvim_win_set_height, w, (key == "chat" and ih > 0) and math.max(2, h - ih - 1) or h)
      vim.wo[w].winfixheight = true
    end
  end
  if ih > 0 then
    pcall(api.nvim_win_set_height, iw, ih)
    vim.wo[iw].winfixheight = true
  end
  if valid_win(S.wins.log) then pcall(api.nvim_win_set_width, S.wins.log, frac(vim.g.xpfi_llm_width, 0.32, cols)) end
  if valid_win(S.wins.iface) then pcall(api.nvim_win_set_width, S.wins.iface, frac(vim.g.xpfi_iface_width, 0.24, cols)) end
  if valid_win(S.wins.base) then
    pcall(api.nvim_win_set_width, S.wins.base, frac(vim.g.xpfi_base_width, 0.22, cols))
    vim.wo[S.wins.base].winfixwidth = true
  end
  if valid_win(S.wins.schema) then
    local col = avail - h - 1
    vim.wo[S.wins.schema].winfixheight = false
    pcall(api.nvim_win_set_height, S.wins.schema, math.max(4, frac(vim.g.xpfi_schema_height, 0.5, col)))
    vim.wo[S.wins.schema].winfixheight = true
  end
  if valid_win(S.wins.card) then
    pcall(api.nvim_win_set_width, S.wins.card, frac(vim.g.xpfi_card_width, 1 / 3, cols))
    vim.wo[S.wins.card].winfixwidth = true
  end
  if valid_win(S.wins.query) then
    pcall(api.nvim_win_set_height, S.wins.query, frac(vim.g.xpfi_query_height, 8, avail))
    vim.wo[S.wins.query].winfixheight = true
  end
  if valid_win(S.wins.ops) then
    pcall(api.nvim_win_set_height, S.wins.ops, frac(vim.g.xpfi_ops_height, 14, avail))
    vim.wo[S.wins.ops].winfixheight = true
  end
  local top = avail - h - 1
  if valid_win(S.wins.ctxs) then
    local n = valid_buf(S.bufs.ctxs) and api.nvim_buf_line_count(S.bufs.ctxs) or 3
    local want = vim.g.xpfi_ctxs_height and frac(vim.g.xpfi_ctxs_height, 0.35, top) or math.min(n, math.floor(top * 0.35))
    vim.wo[S.wins.ctxs].winfixheight = false
    pcall(api.nvim_win_set_height, S.wins.ctxs, math.max(3, want))
    vim.wo[S.wins.ctxs].winfixheight = true
  end
end

--- XPFI's and TAPE's windows show the console and the results of shown()
local function show_ctx()
  if not S then return end
  local n = shown()
  local buf = chat_buf(n)
  local w = S.wins.chat
  if valid_win(w) and api.nvim_win_get_buf(w) ~= buf then
    api.nvim_win_set_buf(w, buf)
    chat_opts(w)
    pcall(api.nvim_win_set_cursor, w, { api.nvim_buf_line_count(buf), 0 })
  end
  local cop = n == 0 and not S.tape_at_base and valid_buf(S.bufs.cop)
  local db = cop and S.bufs.cop or data_buf(n)
  w = S.wins.data
  if valid_win(w) and api.nvim_win_get_buf(w) ~= db then
    api.nvim_win_set_buf(w, db)
    if cop then
      cop_opts(w)
      if (S.docs.cop or {}).mode ~= "file" then pcall(api.nvim_win_set_cursor, w, { api.nvim_buf_line_count(db), 0 }) end
    else
      data_opts(w)
      data_scroll(db)
    end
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
  for _, key in ipairs({ "base", "schema", "data", "query", "ops", "card", "ctxs", "chat", "input", "log", "iface" }) do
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
  if not W.input and valid_buf(S.bufs.input) then
    W.input = api.nvim_open_win(S.bufs.input, false, { split = "below", win = W.chat })
  end
  if joined() and not W.iface then
    W.iface = api.nvim_open_win(S.bufs.iface, false, { split = "right", win = W.log })
  elseif not joined() and W.iface then
    if api.nvim_get_current_win() == W.iface then api.nvim_set_current_win(W.chat) end
    pcall(api.nvim_win_close, W.iface, true)
    W.iface = nil
  end
  if not W.base then W.base = api.nvim_open_win(S.bufs.base, false, { split = "left", win = W.data }) end
  if S.schema_open and not W.schema then
    W.schema = api.nvim_open_win(S.bufs.schema, false, { split = "below", win = W.base })
  elseif not S.schema_open and W.schema then
    if api.nvim_get_current_win() == W.schema then api.nvim_set_current_win(W.base) end
    pcall(api.nvim_win_close, W.schema, true)
    W.schema = nil
  end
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
  if valid_win(W.input) then
    pane_opts(W.input, true)
    vim.wo[W.input].linebreak, vim.wo[W.input].breakindent = true, true
    input_hl(W.input)
  end
  if valid_buf(S.bufs.cop) and api.nvim_win_get_buf(W.data) == S.bufs.cop then cop_opts(W.data) else data_opts(W.data) end
  for _, key in ipairs({ "log", "iface" }) do
    local w = W[key]
    if valid_win(w) then
      pane_opts(w, true)
      vim.wo[w].winhighlight = ("WinBar:Xpfi%s,WinBarNC:Xpfi%s"):gsub("%%s", COLOR[key] .. "Bar")
    end
  end
  for key, color in pairs({ card = "Ctx", ctxs = "List", schema = "Schema", base = "Base" }) do
    local w = W[key]
    if valid_win(w) then
      pane_opts(w, key == "card")
      vim.wo[w].linebreak, vim.wo[w].breakindent = true, true
      vim.wo[w].cursorline = key ~= "card"
      vim.wo[w].winhighlight = ("WinBar:Xpfi%sBar,WinBarNC:Xpfi%sBar"):format(color, color)
    end
  end
  if valid_win(W.ops) then
    pane_opts(W.ops, false)
    vim.wo[W.ops].cursorline = true
    vim.wo[W.ops].winhighlight = "WinBar:XpfiOpsBar,WinBarNC:XpfiOpsBar"
  end
  if valid_win(W.query) then
    pane_opts(W.query, true)
    vim.wo[W.query].number = true
    vim.wo[W.query].winhighlight = "WinBar:XpfiQueryBar,WinBarNC:XpfiQueryBar"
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
        local edge = "XpfiEdge" .. tostring(c[3] or "Old")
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

-- ---------------------------------------------------------------- no floats: a cell in full, a description, a query
--- shown in XPFI under the console's last line (not kept in its history)
local SHOW_MAX = 80
local function show_text(title, text)
  if not S then return end
  local lines = vim.split(tostring(text or ""), "\n", { plain = true })
  local out = { "▤ " .. tostring(title or "") }
  for i = 1, math.min(#lines, SHOW_MAX) do out[#out + 1] = "  " .. lines[i] end
  if #lines > SHOW_MAX then out[#out + 1] = ("  … %d more lines"):format(#lines - SHOW_MAX) end
  route({ t = "w", text = table.concat(out, "\n"), hl = "XpfiQuery" })
end

-- ---------------------------------------------------------------- the QUERY editor
local QUERY_FT = { postgres = "sql", sqlite = "sql", duckdb = "sql", clickhouse = "sql", memgraph = "cypher",
  neo4j = "cypher", mongodb = "json", redis = "text" }

local function query_text()
  local b = S and S.bufs.query
  if not valid_buf(b) then return "" end
  return vim.trim(table.concat(api.nvim_buf_get_lines(b, 0, -1, false), "\n"))
end

local function run_query(kind)
  local q = query_text()
  if q == "" then return notify("the QUERY editor is empty", vim.log.levels.WARN) end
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
  local eng = engine_of_ctx()
  local ft = QUERY_FT[eng or ""] or "sql"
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

-- ---------------------------------------------------------------- SCHEMA on demand (the database side), the base console
function M.schema(toggle)
  if not S then return end
  if toggle and S.schema_open then
    S.schema_open = false
  else
    S.schema_open = true
  end
  if in_tab() then layout() end
  if S.schema_open and valid_win(S.wins.schema) then api.nvim_set_current_win(S.wins.schema); vim.cmd("stopinsert") end
end

-- ---------------------------------------------------------------- navigation
--- A command asks a secret (a password …): typed hidden, never shown in the console.
local function secret_input()
  local p = S and S.state and nn(S.state.pending) and S.state.pending or nil
  if not (p and p.kind == "secret") then return false end
  vim.schedule(function()
    local ok, v = pcall(fn.inputsecret, "🔒 " .. tostring(p.text or "secret") .. " ")
    if ok and v and v ~= "" then send({ t = "input", text = v, c = p.c or 0 }) end
  end)
  return true
end

function M.focus(key)
  if not (S and S.wins) then return end
  if key == "chat" then key = "input" elseif key == "console" then key = "chat" end -- "chat": where you type
  if key == "input" and secret_input() then return end
  local w = S.wins[key]
  if not valid_win(w) then w, key = S.wins.input, "input" end
  if not valid_win(w) then w, key = S.wins.chat, "chat" end
  if not valid_win(w) then return end
  api.nvim_set_current_win(w)
  if key == "input" then vim.cmd("startinsert!") else vim.cmd("stopinsert") end
end

local ORDER = { "base", "schema", "data", "query", "ops", "card", "ctxs", "chat", "input", "log", "iface" }
local function cycle(delta)
  if not (S and in_tab()) then return end
  local list = {}
  for _, k in ipairs(ORDER) do if valid_win(S.wins[k]) then list[#list + 1] = k end end
  if #list == 0 then return end
  local i = 1
  for n, k in ipairs(list) do if S.wins[k] == api.nvim_get_current_win() then i = n end end
  local k = list[(i - 1 + delta) % #list + 1]
  M.focus(k == "chat" and "console" or k)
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
--- n: a context · 0: the base console · nil: the current context
local function set_view(n)
  if not S then return end
  if n ~= nil and n == current() then n = nil end
  S.sview = n
  local key = n == nil and "cur" or n
  if S.view_sent ~= key then
    S.view_sent = key
    send({ t = "op", op = "view", c = n or vim.NIL })
  end
  show_ctx()
  refresh_bars()
end

function M.base()
  if not S then return end
  if not in_tab() then M.show() end
  S.tape_at_base = false
  set_view(0)
  M.focus("chat")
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

--- TAPE: put the cursor on result r (of the context shown)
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

local function on_cop(msg)
  local buf = S.bufs.cop
  if not valid_buf(buf) then return end
  local w = S.wins.data
  local here = valid_win(w) and api.nvim_win_get_buf(w) == buf
  local old = S.docs.cop or {}
  local at_end = here and api.nvim_win_get_cursor(w)[1] >= api.nvim_buf_line_count(buf) - 1
  local keep = here and api.nvim_win_get_cursor(w) or nil
  S.docs.cop = msg
  set_doc(buf, msg.lines, msg.hls, msg.rows)
  if here and (msg.nowrap == true) ~= (old.nowrap == true) then
    cop_opts(w)
    if msg.nowrap == true then api.nvim_win_call(w, function() fn.winrestview({ leftcol = 0 }) end) end
  end
  if here then
    local last = api.nvim_buf_line_count(buf)
    if (msg.mode == "file" and (old.mode ~= "file" or old.path ~= msg.path)) or (msg.mode == "ops" and old.mode ~= "ops") then
      pcall(api.nvim_win_set_cursor, w, { 1, 0 })
    elseif msg.mode == "ops" and keep then -- a refresh: the cursor stays
      pcall(api.nvim_win_set_cursor, w, { math.min(keep[1], last), keep[2] })
    elseif msg.mode == "live" and (old.mode ~= "live" or at_end or api.nvim_get_current_win() ~= w) then
      pcall(api.nvim_win_set_cursor, w, { last, 0 })
    elseif keep then
      pcall(api.nvim_win_set_cursor, w, { math.min(keep[1], last), keep[2] })
    end
  end
  refresh_bars()
end

local function on_state(msg)
  local was_joined = joined()
  S.state = msg
  local p = nn(msg.pending) and msg.pending or nil
  if p and nn(p.left) then
    local key = tostring(p.kind) .. "|" .. tostring(p.text)
    if S.pkey ~= key then S.pkey, S.pdl = key, os.time() + tonumber(p.left) end
  else
    S.pkey, S.pdl = nil, nil
  end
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
  elseif msg.t == "cop" then
    on_cop(msg)
  elseif msg.t == "card" or msg.t == "ctxs" or msg.t == "schema" or msg.t == "ops" or msg.t == "base" then
    on_doc(msg.t, msg)
  elseif msg.t == "open" then
    M.edit(msg.path)
  elseif msg.t == "view" then
    set_view(nn(msg.c) and msg.c or nil)
  elseif msg.t == "cell" or msg.t == "info" then
    show_text(msg.title or "", msg.text or "")
  elseif msg.t == "ask" then
    local what = ((msg.kind == "approve" and "approve ") or ((msg.kind == "plan" or msg.kind == "extend") and "") or "asks: ")
      .. tostring(msg.text or "")
    if in_tab() then
      set_view(nil)
      if api.nvim_get_current_win() ~= S.wins.chat then M.focus("chat") end
    else
      notify(what .. "  (xpfik: answer in its tab, or :XpfiAsk <answer>)", vim.log.levels.WARN)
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
  chat_note("xpfi stopped (exit " .. tostring(code) .. "). :Xpfi restarts it.", code == 0 and "Comment" or "ErrorMsg")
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
  vim.keymap.set("n", "gb", function() M.base() end, o)
end

local function pane_keys(b)
  nav_keys(b)
  local o = { buffer = b, silent = true, nowait = true }
  vim.keymap.set("n", "n", function() M.base() end, o)
  vim.keymap.set("n", "c", function() submit("===c") end, o)
  vim.keymap.set("n", "x", function() submit("===x") end, o)
  vim.keymap.set("n", "r", function() send({ t = "op", op = "refresh" }) end, o)
  vim.keymap.set("n", "Q", function() M.query() end, o)
  vim.keymap.set("n", "O", function() M.ops(true) end, o)
  vim.keymap.set("n", "S", function() M.schema(true) end, o)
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
  if mb > (tonumber(vim.g.xpfi_open_max_mb) or 512) then
    local ok = fn.confirm(string.format("%s is %.0f MB: open it in Neovim?", fn.fnamemodify(path, ":t"), mb), "&Yes\n&No", 2)
    if ok ~= 1 then return end
  end
  if not M.back() then vim.cmd("tabnew") end
  vim.cmd("view " .. fn.fnameescape(path))
end

--- a file to edit (a pocket note, a document, a trail) in the tab you came from
function M.edit(path)
  path = tostring(path or "")
  if path == "" then return end
  if not M.back() then vim.cmd("tabnew") end
  vim.cmd("edit " .. fn.fnameescape(path))
end

--- XPFI shows context n's console at its line "┌─ <sid>" (the last visit of that sub-context)
local function goto_sub(n, sid)
  if not (S and nn(sid)) then return end
  set_view(n)
  local buf = chat_buf(n)
  local function jump()
    local lines = api.nvim_buf_get_lines(buf, 0, -1, false)
    for i = #lines, 1, -1 do
      if lines[i]:find("┌─ " .. sid .. " ", 1, true) then
        local w = S.wins.chat
        if valid_win(w) then
          api.nvim_set_current_win(w)
          vim.cmd("stopinsert")
          pcall(api.nvim_win_set_cursor, w, { i, 0 })
          vim.cmd("normal! zt")
        end
        return true
      end
    end
  end
  if not jump() then vim.defer_fn(function() if not jump() then notify(sid .. ": not in the console yet") end end, 400) end
end

local function doc_cr(key)
  return function()
    local r = row_of(key)
    if not r then return end
    if key == "base" then
      if nn(r.cop) then return M.cop(nil, r.cop) end
      if nn(r.bsec) then return send({ t = "op", op = "bfold", key = r.bsec }) end
      if nn(r.res) then return M.cop(r.res) end
      if nn(r.ev) then return send({ t = "op", op = "dispatch", ev = r.ev }) end
      if nn(r.file) then return (r.edit and M.edit or open_file)(r.file) end
      if nn(r.tool) then return send({ t = "op", op = "tool", name = r.tool }) end
      if nn(r.schema) then return M.schema(false) end
      if nn(r.n) then return view(r.n) end
      return
    end
    -- a journey at work is never cut by looking elsewhere: then <CR> only shows the context
    local busy = S.state and S.state.busy
    if nn(r.sid) and nn(r.n) then
      if key == "ctxs" and r.n ~= current() and not busy then send({ t = "op", op = "goto", c = r.n }) end
      return goto_sub(r.n, r.sid)
    end
    if nn(r.item) and nn(r.n) then return notify("item " .. tostring(r.item) .. ": not delved into yet (d: delve into it next)") end
    if nn(r.file) then return open_file(r.file) end
    if key == "ctxs" and nn(r.n) then
      set_view(r.n)
      if r.n ~= current() and not busy then send({ t = "op", op = "goto", c = r.n }) end
      return M.focus("chat")
    end
    if nn(r.pin) and nn(r.id) then return send({ t = "op", op = "pin", id = r.id, c = shown() ~= 0 and shown() or nil }) end
    if nn(r.i) then send({ t = "op", op = "incident", i = r.i }); return M.focus("chat") end
    if nn(r.r) then return goto_result(r.r) end
    if nn(r.n) then view(r.n) end
  end
end

--- COP shows a file (a resource entry …), a view ("ops": CTX_Ops); neither: the live report of the base
function M.cop(path, view_)
  if not S then return end
  if not in_tab() then M.show() end
  S.tape_at_base = false
  if shown() ~= 0 then set_view(0) else show_ctx() end
  send({ t = "op", op = "cop", path = path or vim.NIL, view = view_ or vim.NIL })
end

local function base_fold()
  local r = row_of("base")
  local key = r and (nn(r.bsec) and r.bsec or nn(r.under) and r.under) or nil
  if key then send({ t = "op", op = "bfold", key = key }) end
end

local function cop_row()
  local w = S and S.wins.data
  if not (valid_win(w) and api.nvim_win_get_buf(w) == S.bufs.cop and S.docs.cop) then return nil end
  local r = (S.docs.cop.rows or {})[tostring(api.nvim_win_get_cursor(w)[1] - 1)]
  return type(r) == "table" and r or nil
end

local function cop_cr()
  local r = cop_row()
  if not r then return end
  if nn(r.res) then return M.cop(r.res) end
  if nn(r.file) then return M.cop(r.file) end
  if nn(r.n) then return view(r.n) end
end

-- SCHEMA: <CR> pins, o folds; a click on ▸▾ folds, on the name pins
local function schema_act(how)
  local r = row_of("schema")
  if not (r and nn(r.id)) then return end
  if how == "fold" then
    if r.kids then send({ t = "op", op = "fold", id = r.id }) end
  elseif how == "pin" then
    if r.kind == "conn" or r.kind == "db" or r.kind == "schema" or r.kind == "group" then
      if r.kids then return send({ t = "op", op = "fold", id = r.id }) end
    end
    send({ t = "op", op = "pin", id = r.id, c = shown() ~= 0 and shown() or nil })
  elseif how == "describe" then
    send({ t = "op", op = "describe", id = r.id })
  elseif how == "schema" then
    send({ t = "op", op = "schema", conn = r.conn })
  elseif how == "profile" then
    send({ t = "op", op = "profile", id = r.id, c = shown() ~= 0 and shown() or nil })
  elseif how == "backup" or how == "logs" then
    if not nn(r.conn) then return notify("no connection under the cursor", vim.log.levels.WARN) end
    send({ t = "op", op = how == "backup" and "backup" or "ops_logs", name = r.conn, c = shown() ~= 0 and shown() or nil })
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

-- TAPE: the cell under the cursor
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
  if nn(m.query) and m.query ~= "" then show_text("r" .. tostring(m.r) .. " · query", m.query) end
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
  vim.keymap.set("n", "T", function() -- at base: back to the COP
    if shown() == 0 then S.tape_at_base = false; show_ctx(); refresh_bars() end
  end, o)
  vim.keymap.set("n", "]]", function() data_jump(1) end, o)
  vim.keymap.set("n", "[[", function() data_jump(-1) end, o)
  vim.keymap.set("n", "v", on_mark(function(m) send({ t = "op", op = "view_result", c = shown(), r = m.r }) end), o)
  vim.keymap.set("n", "+", on_mark(function(m) send({ t = "op", op = "more", c = shown(), r = m.r }) end), o)
  vim.keymap.set("n", "K", data_cell, o)
  vim.keymap.set("n", "<CR>", data_cell, o)
  vim.keymap.set("n", "yq", on_mark(function(m)
    fn.setreg('"', m.query or ""); fn.setreg("+", m.query or "")
    notify("yanked the query of r" .. tostring(m.r))
  end), o)
  vim.keymap.set("n", "Q", function()
    local m = data_cursor()
    M.query(m and nn(m.query) and m.query ~= "" and ((m.conn and m.conn ~= "" and ("@" .. m.conn .. " ") or "") .. m.query) or nil)
  end, o)
  for key, kind in pairs({ e = "explain", E = "analyze", B = "bench", R = "query" }) do
    vim.keymap.set("n", key, on_mark(function(m) send({ t = "op", op = "rerun", c = shown(), r = m.r, kind = kind }) end), o)
  end
  vim.keymap.set("n", "X", on_mark(function(m)
    if m.export == "running" then return notify("r" .. tostring(m.r) .. " is being written") end
    send({ t = "op", op = "export", c = shown(), r = m.r })
  end), o)
  -- gX: the format first (a container command's output: raw as printed, or csv / jsonl records)
  vim.keymap.set("n", "gX", on_mark(function(m)
    if m.export == "running" then return notify("r" .. tostring(m.r) .. " is being written") end
    local fmts = m.conn == "container" and { "raw", "csv", "jsonl" } or { "csv", "jsonl" }
    local c, r = shown(), m.r
    vim.ui.select(fmts, { prompt = "export r" .. tostring(r) .. " as" }, function(f)
      if f then send({ t = "op", op = "export", c = c, r = r, format = f }) end
    end)
  end), o)
  vim.keymap.set("n", "o", on_mark(function(m)
    if nn(m.file) then return open_file(m.file) end
    notify(m.export == "running" and ("r" .. tostring(m.r) .. " is still being written")
      or ("r" .. tostring(m.r) .. " has no file: X writes the whole result to one"))
  end), o)
end

-- OPS: the row under the cursor carries ct (a container), conn, i (an incident), n (a context), b + file (a backup)
local function ops_act(how)
  local r = row_of("ops")
  if not r then return end
  local c = shown() ~= 0 and shown() or nil
  if how == "open" then
    if nn(r.file) then return open_file(r.file) end
    if nn(r.i) then send({ t = "op", op = "incident", i = r.i }); return M.focus("chat") end
    if nn(r.ct) then return send({ t = "op", op = "pin", id = "containers/container/" .. r.ct, c = c }) end
    if nn(r.n) then return view(r.n) end
    if nn(r.b) then return notify("b" .. tostring(r.b) .. ": its file is gone", vim.log.levels.WARN) end
    return
  end
  local name = how == "backup" and r.conn or (nn(r.ct) and r.ct or r.conn)
  if not nn(name) or name == "" then
    return notify(how == "backup" and "no connection on this line (a container xpfi does not query)" or "no container on this line",
      vim.log.levels.WARN)
  end
  if how == "inspect" and not nn(r.ct) then return notify("no container on this line", vim.log.levels.WARN) end
  send({ t = "op", op = ({ logs = "ops_logs", inspect = "ops_inspect", backup = "backup" })[how], name = name, c = c })
  M.focus("chat")
end

-- ---------------------------------------------------------------- INPUT: a normal buffer you write in, under XPFI
-- Several lines as in any buffer: <C-j> (or <CR> in normal mode's o / O …) a new line, <CR> in insert mode sends them
-- all to the context XPFI shows. <Up> / <Down> move a screen row; only from the first row of the first line / the
-- last row of the last line to the previous / next entry of the history (the previous one comes with the cursor on
-- its last line, the next one on its first; after the newest: what was being typed). It grows with its text, up to
-- g:xpfi_input_max rows (8).
-- The history: g:xpfi_history_file (default stdpath("data")/xpfi_history; mksk's format), shared by every console;
-- never a hidden answer, a ===ty line or a pocket one.
local HIST_MAX = 1000

local function hist_file() return vim.g.xpfi_history_file or (fn.stdpath("data") .. "/xpfi_history") end

local function hist_load()
  local hist, cur = {}, nil
  local f = io.open(hist_file(), "r")
  if not f then return hist end
  for line in f:lines() do
    if line:sub(1, 1) == "+" then
      cur = cur and (cur .. "\n" .. line:sub(2)) or line:sub(2)
    elseif cur then
      hist[#hist + 1], cur = cur, nil
    end
  end
  if cur then hist[#hist + 1] = cur end
  f:close()
  while #hist > HIST_MAX do table.remove(hist, 1) end
  return hist
end

local function hist() S.hist = S.hist or hist_load(); return S.hist end

local function hist_add(text)
  local h = hist()
  local p = S.state and nn(S.state.pending) and S.state.pending or nil
  if text == "" or h[#h] == text or (p and p.kind == "secret") or text:match("^===ty") or text:match("^===pk") then
    return
  end
  h[#h + 1] = text
  if #h > HIST_MAX then table.remove(h, 1) end
  local f = io.open(hist_file(), "a")
  if not f then return end
  f:write("\n# " .. os.date("!%Y-%m-%dT%H:%M:%SZ") .. "\n")
  for line in (text .. "\n"):gmatch("(.-)\n") do f:write("+" .. line .. "\n") end
  f:close()
end

local function input_buf() return S and S.bufs.input end

local function input_text()
  local b = input_buf()
  if not valid_buf(b) then return "" end
  return table.concat(api.nvim_buf_get_lines(b, 0, -1, false), "\n")
end

input_rows = function() -- the rows its text takes in INPUT's window (1 … g:xpfi_input_max)
  local w = S and S.wins.input
  local rows = 1
  if valid_win(w) then
    local ok, r = pcall(api.nvim_win_text_height, w, {})
    if ok and r then rows = r.all end
  end
  return math.max(1, math.min(rows, tonumber(vim.g.xpfi_input_max) or 8))
end

local function input_fit() -- resized only when its text wants another height (never a loop on a small screen)
  local w = S and S.wins.input
  if not valid_win(w) then return end
  local want = input_rows() + 1 -- + its header
  if want ~= S.input_want then
    S.input_want = want
    sizes()
  end
end

local function input_set(text, at_end) -- a history entry: the cursor on its last line (<Up>) or its first (<Down>)
  local b = input_buf()
  if not valid_buf(b) then return end
  local lines = vim.split(text or "", "\n", { plain = true })
  api.nvim_buf_set_lines(b, 0, -1, false, lines)
  local row = at_end and #lines or 1
  local w = S.wins.input
  if valid_win(w) then pcall(api.nvim_win_set_cursor, w, { row, #lines[row] }) end
  input_fit()
end

local function input_send()
  local text = vim.trim(input_text())
  local p = S.state and nn(S.state.pending) and S.state.pending or nil
  if text == "" then
    if p and p.kind == "secret" then secret_input() end
    return
  end
  S.hidx, S.hdraft = nil, nil
  api.nvim_buf_set_lines(input_buf(), 0, -1, false, { "" })
  input_fit()
  hist_add(text)
  submit(text, shown())
end

local function at_edge(dir) -- the cursor on INPUT's first screen row (dir < 0) / its last one (dir > 0)
  local w = api.nvim_get_current_win()
  local b = api.nvim_win_get_buf(w)
  local row, col = unpack(api.nvim_win_get_cursor(w))
  if (dir < 0 and row > 1) or (dir > 0 and row < api.nvim_buf_line_count(b)) then return false end
  local line = api.nvim_buf_get_lines(b, row - 1, row, false)[1] or ""
  if #line == 0 then return true end
  local here = fn.screenpos(w, row, math.max(1, math.min(#line, col + 1))).row
  if here == 0 then return true end
  local edge = fn.screenpos(w, row, dir < 0 and 1 or #line).row
  return edge ~= 0 and here == edge
end

local function input_up()
  if not at_edge(-1) then return vim.cmd("normal! gk") end
  local h = hist()
  if #h == 0 then return end
  if not S.hidx then S.hidx, S.hdraft = #h + 1, input_text() end
  if S.hidx <= 1 then return end
  S.hidx = S.hidx - 1
  input_set(h[S.hidx], true)
end

local function input_down()
  if not at_edge(1) then return vim.cmd("normal! gj") end
  if not S.hidx then return end
  local h = hist()
  S.hidx = S.hidx + 1
  if S.hidx > #h then
    local draft = S.hdraft or ""
    S.hidx, S.hdraft = nil, nil
    return input_set(draft, false)
  end
  input_set(h[S.hidx], false)
end

local function input_keys(b)
  local o = { buffer = b, silent = true, nowait = true }
  vim.keymap.set({ "n", "i" }, "<CR>", input_send, o)
  vim.keymap.set("i", "<C-j>", "<CR>", { buffer = b, silent = true }) -- not remapped: a new line
  vim.keymap.set({ "n", "i" }, "<Up>", input_up, o)
  vim.keymap.set({ "n", "i" }, "<Down>", input_down, o)
  vim.keymap.set({ "n", "i" }, "<C-c>", interrupt, o)
  vim.keymap.set("n", "<Tab>", function() cycle(1) end, o)
  vim.keymap.set("n", "<S-Tab>", function() cycle(-1) end, o)
  vim.keymap.set("n", "q", function() M.back() end, o)
  vim.keymap.set("n", "gb", function() M.base() end, o)
  local queued = false -- it grows / shrinks with its text: on every change, once per round of the event loop
  api.nvim_buf_attach(b, false, { on_lines = function()
    if not queued then
      queued = true
      vim.schedule(function() queued = false; if S then input_fit() end end)
    end
  end })
  api.nvim_create_autocmd("InsertEnter", { buffer = b, callback = function() -- a secret asked: hidden, never typed here
    if S and S.state and nn(S.state.pending) and S.state.pending.kind == "secret" then
      vim.schedule(function() vim.cmd("stopinsert") end)
      secret_input()
    end
  end })
  api.nvim_create_autocmd("WinResized", { group = api.nvim_create_augroup("xpfi_input", { clear = true }),
    callback = function() if S then input_fit() end end })
end

--- XPFI's buffer for context n (0: before the first context): a read-only log from the backend (you type in INPUT)
chat_buf = function(n)
  n = n or 0
  local b = S.chats[n]
  if valid_buf(b) then return b end
  b = api.nvim_create_buf(false, true)
  vim.bo[b].bufhidden = "hide"
  -- markdown (user, 2026-12-10), in base and context consoles; but snake_case is no error here (file and tool names):
  -- markdownError cleared in these buffers only, each time their syntax loads
  api.nvim_create_autocmd("Syntax", { buffer = b, callback = function() vim.cmd("silent! syntax clear markdownError") end })
  vim.bo[b].filetype = "markdown"
  pcall(api.nvim_buf_set_name, b, n == 0 and "xpfi://console/base" or ("xpfi://console/c" .. n))
  vim.bo[b].modifiable = false -- a log: you type in INPUT
  nav_keys(b)
  vim.keymap.set("n", "gH", function() -- the whole console, not only its last --console-lines
    if not S.job then return end
    S.cs[n].loading, S.cs[n].queue = true, {}
    send({ t = "op", op = "hist", c = n, all = true })
  end, { buffer = b, silent = true, nowait = true })
  S.chats[n], S.chatn[b] = b, n
  S.cs[n] = { loading = S.job ~= nil, queue = {} }
  if S.cs[n].loading then send({ t = "op", op = "hist", c = n }) end
  return b
end

--- TAPE's buffer for context n: every result it returned, loaded from the backend
data_buf = function(n)
  n = n or 0
  local b = S.datas[n]
  if valid_buf(b) then return b end
  b = api.nvim_create_buf(false, true)
  vim.bo[b].bufhidden = "hide"
  vim.bo[b].filetype = "xpfidata"
  pcall(api.nvim_buf_set_name, b, n == 0 and "xpfi://tape" or ("xpfi://tape/c" .. n))
  api.nvim_buf_set_lines(b, 0, -1, false, { n == 0 and " TAPE — a journey's outputs come here (shell, files, fetches, queries)" or " loading c" .. n .. "'s results…" })
  vim.bo[b].modifiable = false
  data_keys(b)
  S.datas[n], S.datan[b] = b, n
  S.ds[n] = { loading = n > 0 and S.job ~= nil, queue = {}, marks = {}, upto = 0 }
  if S.ds[n].loading then send({ t = "op", op = "data", c = n }) end
  return b
end

local function create_buffers()
  local bufs = {}
  for key, ft in pairs({ log = "xpfilog", iface = "xpfiiface", card = "xpficard", ctxs = "xpfictxs", schema = "xpfischema",
    ops = "xpfiops", base = "xpfibase", cop = "xpficop" }) do
    local b = api.nvim_create_buf(false, true)
    vim.bo[b].bufhidden = "hide"
    vim.bo[b].filetype = ft
    vim.bo[b].modifiable = false
    pcall(api.nvim_buf_set_name, b, "xpfi://" .. (({ log = "llm", card = "context", ctxs = "contexts" })[key] or key))
    bufs[key] = b
  end
  nav_keys(bufs.log)
  nav_keys(bufs.iface)
  for _, key in ipairs({ "card", "ctxs", "base" }) do
    pane_keys(bufs[key])
    vim.keymap.set("n", "<CR>", doc_cr(key), { buffer = bufs[key], silent = true, nowait = true })
  end
  -- CONTEXTS: o (za) opens / closes a context's sub-contexts, like a folder
  for _, k in ipairs({ "o", "za" }) do
    vim.keymap.set("n", k, function()
      local r = row_of("ctxs")
      if r and nn(r.n) then send({ t = "op", op = "fold", c = r.n }) end
    end, { buffer = bufs.ctxs, silent = true, nowait = true })
  end
  -- BASE: D drops an event · a writes a new pocket note · K on a tool: what it is
  local bo = { buffer = bufs.base, silent = true, nowait = true }
  vim.keymap.set("n", "D", function()
    local r = row_of("base")
    if r and nn(r.ev) then send({ t = "op", op = "drop", ev = r.ev }) else notify("no event on this line") end
  end, bo)
  vim.keymap.set("n", "a", function()
    vim.ui.input({ prompt = "new pocket note: " }, function(name)
      if name and vim.trim(name) ~= "" then send({ t = "op", op = "pocket_new", name = vim.trim(name) }) end
    end)
  end, bo)
  vim.keymap.set("n", "K", function()
    local r = row_of("base")
    if r and nn(r.tool) then send({ t = "op", op = "tool", name = r.tool }) end
  end, bo)
  -- BASE is a tree: o / za fold the section under the cursor; a click on a section folds it, on a resource shows it
  vim.keymap.set("n", "o", base_fold, bo)
  vim.keymap.set("n", "za", base_fold, bo)
  vim.keymap.set("n", "<LeftRelease>", function()
    vim.schedule(function()
      local r = row_of("base")
      if r and (nn(r.bsec) or nn(r.res) or nn(r.cop)) then doc_cr("base")() end
    end)
  end, bo)
  -- COP: <CR> / a click on a line with a file shows it · L / <BS> the live report · e edits the file shown ·
  -- T: the base's TAPE instead (T there: back to COP)
  local cb = bufs.cop
  pane_keys(cb)
  local cpo = { buffer = cb, silent = true, nowait = true }
  vim.keymap.set("n", "<CR>", cop_cr, cpo)
  vim.keymap.set("n", "<LeftRelease>", function()
    vim.schedule(function() local r = cop_row(); if r and (nn(r.res) or nn(r.file)) then cop_cr() end end)
  end, cpo)
  vim.keymap.set("n", "L", function() M.cop(nil) end, cpo)
  vim.keymap.set("n", "C", function() M.cop(nil, "ops") end, cpo)
  vim.keymap.set("n", "<BS>", function() M.cop(nil) end, cpo)
  vim.keymap.set("n", "e", function()
    local cd = S.docs.cop or {}
    if cd.mode == "file" and nn(cd.path) then M.edit(cd.path) else notify("COP shows the live report: no file to edit") end
  end, cpo)
  vim.keymap.set("n", "T", function() S.tape_at_base = true; show_ctx(); refresh_bars() end, cpo)
  -- CONTEXT: d delves into the item under the cursor next · g gives up the step at work
  local co = { buffer = bufs.card, silent = true, nowait = true }
  vim.keymap.set("n", "d", function()
    local r = row_of("card")
    if r and nn(r.item) then send({ t = "op", op = "item", c = r.n, k = r.item, ["do"] = "delve" })
    else notify("no plan item on this line") end
  end, co)
  vim.keymap.set("n", "gu", function()
    local cy = S.state and nn(S.state.cyc) and S.state.cyc or nil
    if cy and nn(cy.sid) and cy.sid ~= "" then send({ t = "op", op = "item", c = cy.n, k = cy.sub, ["do"] = "giveup" })
    else notify("no sub-context at work") end
  end, co)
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
  for key, text in pairs({ card = " CONTEXT — waiting for xpfi…", ctxs = " CONTEXTS", schema = " SCHEMA — connecting…",
    ops = " OPS — looking at the machine…", base = " BASE — coming home…", cop = " COP — the base, live…" }) do
    vim.bo[bufs[key]].modifiable = true
    api.nvim_buf_set_lines(bufs[key], 0, -1, false, { text })
    vim.bo[bufs[key]].modifiable = false
  end
  -- the QUERY editor: a normal buffer you write in
  local qb = api.nvim_create_buf(false, true)
  vim.bo[qb].bufhidden = "hide"
  vim.bo[qb].filetype = "sql"
  pcall(api.nvim_buf_set_name, qb, "xpfi://query")
  local qo = { buffer = qb, silent = true, nowait = true }
  vim.keymap.set({ "n", "i" }, "<C-s>", function() vim.cmd("stopinsert"); run_query("query") end, qo)
  vim.keymap.set("n", "<CR>", function() run_query("query") end, qo)
  vim.keymap.set("n", "E", function() run_query("analyze") end, qo)
  vim.keymap.set("n", "B", function() run_query("bench") end, qo)
  vim.keymap.set("n", "q", close_query, qo)
  vim.keymap.set("n", "<Tab>", function() cycle(1) end, qo)
  vim.keymap.set("n", "<S-Tab>", function() cycle(-1) end, qo)
  bufs.query = qb
  local ib = api.nvim_create_buf(false, true) -- INPUT: a normal buffer you write in, under XPFI
  vim.bo[ib].bufhidden = "hide"
  vim.bo[ib].filetype = "xpfiinput"
  pcall(api.nvim_buf_set_name, ib, "xpfi://input")
  vim.b[ib].copilot_enabled = false -- its ghost text would take <Tab> and the arrows here
  input_keys(ib)
  bufs.input = ib
  return bufs
end

-- ---------------------------------------------------------------- lifecycle
local function normalize_args(args)
  args = args or vim.g.xpfi_args or {}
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
  if ok and type(bus) == "table" and bus.resolve_args then out = bus.resolve_args(out, { by = "xpfi" }) end
  return out
end

function M.start(args, opts)
  opts = opts or {}
  if S and S.job then
    if opts.show ~= false then M.toggle() end
    return
  end
  args = normalize_args(args)
  local py = vim.g.xpfi_python or (fn.has("win32") == 1 and fn.executable("python") == 1 and "python" or "python3")
  local cmd = { py, "-u", SCRIPT_DIR .. "/xpfi.py" }
  vim.list_extend(cmd, args)
  local old = S
  S = { bufs = old and old.bufs or create_buffers(), wins = old and old.wins or {}, tab = old and old.tab, state = {},
    docs = {}, card = {}, ctxs_total = 0, pins = 0, chats = {}, chatn = {}, cs = {}, datas = {}, datan = {}, ds = {},
    query_open = old and old.query_open or false, ops_open = old and old.ops_open or false,
    schema_open = old and old.schema_open or false,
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
cmd("Xpfi", function(o)
  if #o.fargs > 0 and not (S and S.job) then return M.start(o.fargs) end
  if #o.fargs > 0 then notify("already running (:XpfiQuit first)", vim.log.levels.WARN) end
  M.toggle()
end, { nargs = "*", complete = "file", desc = "Start xpfi / go to its tab / back" })
cmd("XpfiToggle", function() M.toggle() end, { desc = "Go to the xpfi tab / back" })
cmd("XpfiAsk", function(o) M.ask(o.args) end, { nargs = "+", desc = "Type into xpfi: a request, an answer, !query, ===" })
cmd("XpfiNew", function(o)
  if not ensure_started() then return end
  if o.args ~= "" then return submit((o.args:match("^====") and "" or "==== ") .. o.args, 0) end
  M.base()
  local b, w = S.bufs.input, S.wins.input -- INPUT at base, ==== in front of what it holds, ready for the goal
  if valid_buf(b) and valid_win(w) and api.nvim_get_current_win() == w then
    local lines = api.nvim_buf_get_lines(b, 0, -1, false)
    if not lines[1]:match("^====") then lines[1] = "==== " .. lines[1] end
    api.nvim_buf_set_lines(b, 0, -1, false, lines)
    pcall(api.nvim_win_set_cursor, w, { 1, #lines[1] })
    vim.cmd("startinsert!")
  end
end, { nargs = "*", desc = "A new journey: with text, launched at base (==== <text>); without, ==== typed at base" })
cmd("XpfiContinue", function(o) M.ask(vim.trim("===c " .. o.args)) end, { nargs = "*", desc = "Continue the context (===c)" })
cmd("XpfiStop", function() submit("===x") end, { desc = "Stop after this turn (===x)" })
cmd("XpfiQuery", function(o)
  if not ensure_started() then return end
  M.query(o.args)
end, { nargs = "*", desc = "The QUERY editor (with a query: put in it)" })
cmd("XpfiBase", function()
  if not ensure_started() then return end
  M.base()
end, { desc = "The base console: a line typed there starts a new journey" })
cmd("XpfiSchema", function()
  if not ensure_started() then return end
  M.schema(true)
end, { desc = "The SCHEMA pane (databases), on demand (again: closes it)" })
cmd("XpfiOps", function()
  if not ensure_started() then return end
  M.ops(true)
end, { desc = "The OPS pane: containers, incidents, backups, audit (again: closes it)" })
cmd("XpfiQuit", M.quit, { desc = "Stop xpfi" })

if vim.g.xpfi_toggle_key then
  vim.keymap.set({ "n", "i", "t" }, vim.g.xpfi_toggle_key, function()
    if fn.mode() == "t" or fn.mode() == "i" then vim.cmd("stopinsert") end
    M.toggle()
  end, { silent = true, desc = "xpfi tab: go / back" })
end

local aug = api.nvim_create_augroup("xpfi", { clear = true })
api.nvim_create_autocmd("VimResized", { group = aug, callback = function() if in_tab() then sizes() end end })
api.nvim_create_autocmd("TabEnter", { group = aug, callback = function() if in_tab() then layout() end end })
api.nvim_create_autocmd("TabClosed", { group = aug, callback = function()
  if S and S.tab and not api.nvim_tabpage_is_valid(S.tab) then S.tab, S.wins = nil, {} end
end })
api.nvim_create_autocmd("VimLeavePre", { group = aug, callback = function() if S and S.job then send({ t = "quit" }) end end })
api.nvim_create_autocmd("WinEnter", { group = aug, callback = function()
  if not (S and in_tab()) then return end
  local w = api.nvim_get_current_win()
  if w ~= S.wins.chat and w ~= S.wins.query and fn.mode() == "i" then
    vim.cmd("stopinsert")
  end
  -- BASE (a click, <Tab>): XPFI shows the base conversation, TAPE's window the COP
  if w == S.wins.base and S.job and (S.sview ~= 0 or S.tape_at_base) then
    S.tape_at_base = false
    set_view(0)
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
      if key == "schema" then S.schema_open = false end
    end
  end
end })

package.loaded.xpfi = M

do -- one tick a second while an approval counts down (the header shows the seconds left)
  local old = package.loaded["xpfi.tick"]
  if old then pcall(function() old:stop(); old:close() end) end
  local tick = (vim.uv or vim.loop).new_timer()
  tick:start(1000, 1000, vim.schedule_wrap(function() if S and S.pdl and S.job then refresh_bars() end end))
  package.loaded["xpfi.tick"] = tick
end

-- ---------------------------------------------------------------- Intelligence Network
do
  local dir = vim.g.inet_dir and fn.expand(vim.g.inet_dir) or (fn.fnamemodify(SCRIPT_DIR, ":h") .. "/inet")
  local ok, inet = pcall(function() return package.loaded.inet or dofile(dir .. "/inet.lua") end)
  if ok and type(inet) == "table" then
    inet.register_agent("xpfi", {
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

-- `:source xpfi.lua` (xpfi1) starts xpfi and opens its tab, unless g:xpfi_no_autostart is set.
if MODNAME == nil and not vim.g.xpfi_no_autostart then M.start() end

return M
