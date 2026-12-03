-- sgtr.lua: Neovim frontend of singletron 3.0, an SDLC team for one git folder (requires Neovim >= 0.10).
-- Loaded through ~/echo-home/.vim/mimd/vimpage_sgtr (sgtr1 · sgtrk).
--
-- The backend (sgtr.py, same folder) runs sgtr's own copy of singletron (singletron.py, tron_*.py in this folder; the
-- original in ~/echo-home/workstation/lmstudio/singletron is left as it is and shares the memory): your request becomes
-- an OBJECTIVE, a node in Memgraph; singletron works toward it in ITERATIONS (plan → build → test) of a few TURNS each,
-- learns from failures and tests, records what it finds around the objective node, and prepares the next step on the
-- last turn. ==== opens a new objective with a TAIL link back to the last one.
--
-- sgtr has its own tab page:
--     ┌─ OBJECTIVE ◆ o3 add slugify ──── working ─┬─ OBJECTIVES repo-1a2b3c ──────────────── 3 ─┐
--     │ o3 add slugify                             │ ▶ o3  add slugify        WORKING it 2        │  top: the
--     │ ---- OBJECTIVE ----  text, criteria        │   o2  fix the parser     DONE it 3 TEST PASS │  objective
--     │ ---- PLAN ---- ✔ 1. … ● 2. …               ├─ GRAPH repo-1a2b3c:o3 ──────── 9 · memgraph ─┤  card · every
--     │ ---- ALIGNED / LESSONS / FILES ----        │ ---- TAIL / ALIGNED / LINKS / TOUCHED ----   │  objective ·
--     ├─ SGTR ● o3 · it 2 · turn 4/12 · BUILD ─ ⚡ :8080 ─┬─ LLM ─────────────┬─ IFACE ────────────┤  the graph
--     │ o3's history: turns, actions, results,        │ the stream (💭 dim) │ (while joined)     │
--     │ ╭─ ⚙ npm test   each command in a box,         │                     │                    │
--     │ │ its output as it comes (a line typed: input) │                     │                    │
--     └───────────────────────────────────────────────┴────────────────────┴────────────────────┘
--
-- One objective at a time in OBJECTIVE, SGTR and GRAPH: the current one, or the one under OBJECTIVES' cursor. SGTR
-- keeps a history per objective (every line and command box since it began, kept in objectives/o<n>/console.jsonl);
-- a line typed under an objective's history continues THAT objective — a follow-up request when it was achieved —
-- after aligning it with what the other objectives did since (their work, their commits on its files: [ALIGN]).
--
--   :Sgtr [args]           start (in the git folder of the current file; backend args from g:sgtr_args, e.g.
--                          :Sgtr ~/src/proj --turns 8) / go to the sgtr tab / back to your tab (sgtr1, sgtrk)
--   :SgtrAsk <text>        type into sgtr without going to the tab (a request, steering, an answer, a === command)
--   :SgtrNew <text>        a new objective (====) · :SgtrContinue [text] (===c) · :SgtrStop (===x) · :SgtrDiff
--   :SgtrQuit · :InetJoin sgtr / :InetLeave sgtr
--
-- Options: g:sgtr_python, g:sgtr_args (list), g:sgtr_repo (the git folder; default: the current file's),
--          g:sgtr_bottom_height (rows or a fraction; 0.4), g:sgtr_card_width (0.55), g:sgtr_llm_width (0.34),
--          g:sgtr_iface_width (0.26), g:sgtr_objs_height (rows or a fraction of the right column; default: its lines,
--          ≤ 35%), g:sgtr_toggle_key, g:sgtr_no_autostart.
-- In the tab: <Tab>/<S-Tab> next/previous pane · q back to your tab · i the input · <C-c> stop after this turn (while a
--        command runs: interrupt it) · . back to the current objective.
-- Panes: n new objective · c continue · x stop · s status · d diff (stat) · D the whole diff in your tab · / recall ·
--        r redraw. OBJECTIVES: the cursor shows that objective in OBJECTIVE, SGTR and GRAPH; <CR> goes to it (current).
--        OBJECTIVE, GRAPH: <CR> on a file opens it in your tab, on an objective shows it.
-- A command runs (⌨ in SGTR's header): a line typed is its input, <C-d> ends its input, <C-c> interrupts it; a
--        password prompt (the terminal stops echoing: 🔒) asks with hidden input.
-- Edge chips (label + value, the value in the label's colours inverted): OBJECTIVES  DONE it 3 · WORKING · WAITING
--          (a question or an approval) · PAUSED · OPEN · DROPPED, then TEST PASS / FAIL when tests ran.

local MODNAME = ...

do -- sourced again: a running sgtr keeps its session (only its tab is shown); a stopped one gives way to this load
  local old = package.loaded.sgtr
  if MODNAME == nil and type(old) == "table" then
    if type(old.running) == "function" and old.running() then
      if not vim.g.sgtr_no_autostart then old.show() end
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
local NS = api.nvim_create_namespace("sgtr")
local NS_DOC = api.nvim_create_namespace("sgtr_doc")
local NS_PROMPT = api.nvim_create_namespace("sgtr_prompt")
local NS_BOX = api.nvim_create_namespace("sgtr_box")
local PROMPT_CHIP = " SGTR " -- one chip in SGTR's Dark (its colour says where the line goes), then a space
local PROMPT = PROMPT_CHIP .. " "
local BOTTOM = { "chat", "log", "iface" }
local BADGE = { chat = "SGTR", log = "LLM", iface = "IFACE" }
local COLOR = { chat = "Main", log = "Llm", iface = "Iface" }
local S -- the session; nil when not running

-- ---------------------------------------------------------------- highlights (light first: solarized8_high)
local function set_hl()
  local d = function(name, spec) spec.default = true; api.nvim_set_hl(0, name, spec) end
  local light = vim.o.background == "light"
  local P = light and {
    Main = { bar = "#d3e8e2", fg = "#0f3a33", badge = "#2a7d6e", on = "#fbf1c7", cbar = 194, cfg = 23, cb = 30, con = 230,
      mid = "#8cc2b5", mfg = "#0a2a24", cmid = 115, cmfg = 23 },
    Llm = { bar = "#cadbea", fg = "#0b2e3a", badge = "#076678", on = "#fbf1c7", cbar = 153, cfg = 23, cb = 24, con = 230,
      mid = "#7cacbc", mfg = "#08242e", cmid = 109, cmfg = 23 },
    Iface = { bar = "#e7cfdc", fg = "#3a1530", badge = "#8f3f71", on = "#fbf1c7", cbar = 225, cfg = 53, cb = 96, con = 230 },
    Obj = { bar = "#f2e5bc", fg = "#5a4209", badge = "#b57614", on = "#fbf1c7", cbar = 230, cfg = 94, cb = 136, con = 230,
      mid = "#dab979", mfg = "#3d2c05", cmid = 180, cmfg = 58 },
    List = { bar = "#e8dcef", fg = "#341a40", badge = "#7d4e96", on = "#fbf1c7", cbar = 225, cfg = 53, cb = 97, con = 230,
      mid = "#bf9fd0", mfg = "#26122f", cmid = 182, cmfg = 53 },
    Graph = { bar = "#d5e6d3", fg = "#1d3b2a", badge = "#427b58", on = "#fbf1c7", cbar = 194, cfg = 22, cb = 29, con = 230,
      mid = "#9cc3a4", mfg = "#10261a", cmid = 108, cmfg = 22 },
    Ask = { bar = "#f0d6ea", fg = "#4a1240", badge = "#a0447a", on = "#fbf1c7", cbar = 225, cfg = 53, cb = 132, con = 230 },
  } or {
    Main = { bar = "#1f3a35", fg = "#cdeee6", badge = "#6fc2b0", on = "#1d2021", cbar = 23, cfg = 194, cb = 79, con = 234,
      mid = "#3c6b61", mfg = "#e2f6f0", cmid = 66, cmfg = 195 },
    Llm = { bar = "#2a3b48", fg = "#d5e4ee", badge = "#83a598", on = "#1d2021", cbar = 17, cfg = 189, cb = 109, con = 234,
      mid = "#455b60", mfg = "#e4eff6", cmid = 66, cmfg = 195 },
    Iface = { bar = "#43304a", fg = "#f0d8e8", badge = "#d3869b", on = "#1d2021", cbar = 53, cfg = 225, cb = 175, con = 234 },
    Obj = { bar = "#3c3418", fg = "#f2e5bc", badge = "#fabd2f", on = "#1d2021", cbar = 58, cfg = 230, cb = 214, con = 234,
      mid = "#755d1f", mfg = "#fbf0d0", cmid = 94, cmfg = 230 },
    List = { bar = "#36283f", fg = "#ecdcf5", badge = "#c39bd9", on = "#1d2021", cbar = 54, cfg = 225, cb = 183, con = 234,
      mid = "#5e4470", mfg = "#f5ebfb", cmid = 96, cmfg = 231 },
    Graph = { bar = "#263b30", fg = "#cfe8d0", badge = "#8ec07c", on = "#1d2021", cbar = 22, cfg = 194, cb = 108, con = 234,
      mid = "#456b52", mfg = "#e6f4e2", cmid = 65, cmfg = 194 },
    Ask = { bar = "#45203f", fg = "#f6d8ee", badge = "#e08cc4", on = "#1d2021", cbar = 53, cfg = 225, cb = 176, con = 234 },
  }
  -- a header: Badge, then chips — Mid (a shade between the badge and the bar), Dark (inverted colours on a dark
  -- background: the bar's in a light theme, the badge's in a dark one) — then the Bar to the window's edge
  local function dark(p)
    if light then return { bg = p.fg, fg = p.bar, bold = true, ctermbg = p.cfg, ctermfg = p.cbar, cterm = { bold = true } } end
    return { bg = p.on, fg = p.badge, bold = true, ctermbg = p.con, ctermfg = p.cb, cterm = { bold = true } }
  end
  for name, p in pairs(P) do
    d("Sgtr" .. name .. "Bar", { bg = p.bar, fg = p.fg, ctermbg = p.cbar, ctermfg = p.cfg })
    d("Sgtr" .. name .. "Badge", { bg = p.badge, fg = p.on, bold = true, ctermbg = p.cb, ctermfg = p.con, cterm = { bold = true } })
    d("Sgtr" .. name .. "Dark", dark(p))
    if p.mid then
      d("Sgtr" .. name .. "Mid", { bg = p.mid, fg = p.mfg, bold = true, ctermbg = p.cmid, ctermfg = p.cmfg, cterm = { bold = true } })
    end
  end
  d("SgtrPrompt", dark(P.Main)) -- the prompt at SGTR's input line: one chip, SGTR's Dark
  d("SgtrPromptAsk", dark(P.Ask)) -- … while singletron waits for an answer (a question, an approval)
  d("SgtrPromptObj", dark(P.Obj)) -- … after ====: the next line is the new objective
  d("SgtrPromptCmd", dark(P.Llm)) -- … while a command runs: the line is its input
  d("SgtrPromptOld", dark(P.List)) -- … under another objective's history: the line continues THAT objective
  local C = light and { orange = "#af3a03", grey = "#7c6f64", fg = "#3c3836", aqua = "#427b58", yellow = "#b57614",
    green = "#79740e", red = "#9d0006", blue = "#076678", purple = "#8f3f71", magenta = "#a0447a", cyan = "#0e6e8c" }
    or { orange = "#fe8019", grey = "#a89984", fg = "#ebdbb2", aqua = "#8ec07c", yellow = "#fabd2f", green = "#b8bb26",
      red = "#fb4934", blue = "#83a598", purple = "#d3869b", magenta = "#d386b4", cyan = "#7fd4ff" }
  local fg = light and 237 or 223
  local function t(name, col, cterm, style)
    local spec = { fg = col, ctermfg = cterm }
    if style then spec[style] = true; spec.cterm = { [style] = true } end
    d(name, spec)
  end
  -- singletron's colours (the console's), as text colours only: no background on any line
  t("SgtrTitle", C.cyan, 31, "bold") -- " o3 · iteration 2 · 12 turns …"
  t("SgtrTurn", C.grey, 246)
  t("SgtrAct", C.blue, 24)
  t("SgtrReason", C.grey, 246, "italic")
  t("SgtrOk", C.green, 100)
  t("SgtrErr", C.red, 124)
  t("SgtrWarn", C.yellow, 136)
  t("SgtrSay", C.magenta, 132)
  t("SgtrObj", C.orange, 130, "bold")
  t("SgtrAsk", C.purple, 96, "bold")
  t("SgtrDone", C.green, 100, "bold")
  t("SgtrFail", C.red, 124, "bold")
  d("SgtrDim", { link = "Comment" })
  t("SgtrMove", C.cyan, 31)
  t("SgtrUser", C.fg, fg, "bold")
  t("SgtrThink", light and "#8a8a7a" or "#7c7a70", 244, "italic")
  -- a command's box in SGTR: its edge and command in colour, its rows on a tint that tells how it went
  t("SgtrBoxEdge", C.blue, 24)
  t("SgtrBoxCmd", C.fg, fg, "bold")
  d("SgtrBoxRun", light and { bg = "#e4ecef", ctermbg = 255 } or { bg = "#1d2a31", ctermbg = 235 }) -- running
  d("SgtrBoxOk", light and { bg = "#e8eed8", ctermbg = 255 } or { bg = "#1f2a1e", ctermbg = 235 }) -- exit 0
  d("SgtrBoxBad", light and { bg = "#f6e2da", ctermbg = 224 } or { bg = "#2e1c1c", ctermbg = 52 }) -- failed
  -- the OBJECTIVE / OBJECTIVES / GRAPH documents
  t("SgtrSection", C.orange, 130, "bold") -- ---- PLAN ---- : coloured text, no background
  t("SgtrLabel", C.grey, 246, "bold")
  t("SgtrObjN", C.blue, 24, "bold")
  t("SgtrName", C.fg, fg, "bold")
  t("SgtrCur", C.orange, 130, "bold")
  t("SgtrFile", C.aqua, 29)
  t("SgtrSha", C.blue, 24, "bold")
  t("SgtrCode", C.purple, 96)
  -- edge chips: a dark background and a bright text per state (any theme); the value in the same colours inverted
  for name, c in pairs({
    Up = { "#1f3d1f", "#b8f56a", 22, 154 }, Run = { "#102f45", "#7fd4ff", 24, 117 },
    Ask = { "#3d1838", "#f59ad8", 53, 212 }, Warn = { "#4a2a0a", "#ffaf5f", 94, 215 },
    Bad = { "#4a1414", "#ff6b6b", 52, 203 }, Old = { "#303030", "#bcbcbc", 236, 250 },
  }) do
    d("SgtrEdge" .. name, { bg = c[1], fg = c[2], bold = true, ctermbg = c[3], ctermfg = c[4], cterm = { bold = true } })
    d("SgtrEdge" .. name .. "Inv", { bg = c[2], fg = c[1], bold = true, ctermbg = c[4], ctermfg = c[3], cterm = { bold = true } })
  end
end
set_hl()
api.nvim_create_autocmd("ColorScheme", { callback = set_hl })

local function valid_win(w) return w and api.nvim_win_is_valid(w) end
local function valid_buf(b) return b and api.nvim_buf_is_valid(b) end
local function nn(v) return v ~= nil and v ~= vim.NIL end

local function notify(msg, level) vim.notify("sgtr: " .. msg, level or vim.log.levels.INFO) end
local function send(msg)
  if S and S.job then fn.chansend(S.job, vim.json.encode(msg) .. "\n") end
end
local function esc(s) return (tostring(s or ""):gsub("%%", "%%%%")) end
local function in_tab() return S ~= nil and S.tab ~= nil and api.nvim_tabpage_is_valid(S.tab) and api.nvim_get_current_tabpage() == S.tab end
local function win_in_tab(w) return valid_win(w) and S.tab ~= nil and api.nvim_win_get_tabpage(w) == S.tab end

local function current() return S and S.state and nn(S.state.current) and S.state.current or nil end
local function running_cmd() return S and S.state and nn(S.state.cmd) and S.state.cmd or nil end
--- the objective whose history SGTR shows (0: none yet)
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

-- ---------------------------------------------------------------- SGTR: one history per objective
-- rows are {text, {{start byte, end byte, group}…}}; a command's box grows in place (rows inserted at its end), its
-- rows on a tint (NS_BOX) that tells how it went; the input is the prompt line, always the buffer's last.
local function put_rows(buf, at, rows)
  local lines = {}
  for i, r in ipairs(rows) do lines[i] = r[1] end
  api.nvim_buf_set_lines(buf, at, at, false, lines)
  for i, r in ipairs(rows) do
    for _, h in ipairs(r[2] or {}) do
      pcall(api.nvim_buf_set_extmark, buf, NS, at + i - 1, h[1], { end_col = h[2], hl_group = h[3], priority = 60 })
    end
  end
end

local function text_rows(text, hl)
  local rows = {}
  for _, ln in ipairs(vim.split(tostring(text or ""), "\n", { plain = true })) do
    rows[#rows + 1] = { ln, (hl and #ln > 0) and { { 0, #ln, hl } } or {} }
  end
  return rows
end

local function chat_end(buf) return api.nvim_buf_line_count(buf) - 1 end -- before the prompt line

local function box_top(buf, box)
  local ok, pos = pcall(api.nvim_buf_get_extmark_by_id, buf, NS_BOX, box.mark, {})
  return ok and pos and pos[1] or nil
end

local function box_tint(buf, box)
  local top = box_top(buf, box)
  if not top then return end
  local last = top + box.rows - 1
  local line = api.nvim_buf_get_lines(buf, last, last + 1, false)[1] or ""
  local ok, id = pcall(api.nvim_buf_set_extmark, buf, NS_BOX, top, 0,
    { id = box.tint_id, end_row = last, end_col = #line, hl_group = box.tint, hl_eol = true, priority = 40 })
  if ok then box.tint_id = id end
end

local function box_drop_part(buf, box)
  if not box.part then return end
  local top = box_top(buf, box)
  if not top then return end
  local last = top + box.rows - 1
  api.nvim_buf_clear_namespace(buf, NS, last, last + 1)
  api.nvim_buf_set_lines(buf, last, last + 1, false, {})
  box.rows, box.part = box.rows - 1, false
end

local function render(n, msg)
  local buf, cs = S.chats[n], S.cs[n]
  if not (valid_buf(buf) and cs) then return end
  if msg.t == "w" then
    put_rows(buf, chat_end(buf), text_rows(msg.text, nn(msg.hl) and msg.hl or nil))
  elseif msg.t == "box" then
    local id = tostring(msg.id)
    local box = cs.boxes[id]
    if msg.op == "open" or not box then
      local at = chat_end(buf)
      put_rows(buf, at, { msg.op == "open" and msg.row or { "╭─ ⚙ ⋯", { { 0, 7, "SgtrBoxEdge" } } } })
      box = { mark = api.nvim_buf_set_extmark(buf, NS_BOX, at, 0, {}), rows = 1, part = false, tint = nn(msg.tint) and msg.tint or "SgtrBoxRun" }
      cs.boxes[id] = box
      box_tint(buf, box)
      if msg.op == "open" then return scroll_to_end(buf) end
    end
    box_drop_part(buf, box)
    local top = box_top(buf, box)
    if not top then cs.boxes[id] = nil; return end
    if msg.op == "out" then
      local rows = msg.rows or {}
      if #rows > 0 then put_rows(buf, top + box.rows, rows); box.rows = box.rows + #rows end
      if nn(msg.part) then
        put_rows(buf, top + box.rows, { msg.part })
        box.rows, box.part = box.rows + 1, true
      end
    elseif msg.op == "close" then
      put_rows(buf, top + box.rows, { msg.row })
      box.rows = box.rows + 1
      box.tint = nn(msg.tint) and msg.tint or "SgtrBoxOk"
      cs.boxes[id] = nil
    end
    box_tint(buf, box)
  end
  scroll_to_end(buf)
end

local function on_hist(msg)
  local n = msg.n
  local buf, cs = S.chats[n], S.cs[n]
  if not (valid_buf(buf) and cs and cs.loading) then return end
  local lines = msg.lines or {}
  api.nvim_buf_set_lines(buf, 0, 0, false, lines) -- above what is there (nothing: live lines waited in the queue)
  for _, h in ipairs(msg.hls or {}) do
    pcall(api.nvim_buf_set_extmark, buf, NS, h[1], h[2], { end_col = h[3], hl_group = h[4], priority = 60 })
  end
  for _, t in ipairs(msg.tints or {}) do
    local line = lines[t[2] + 1] or ""
    pcall(api.nvim_buf_set_extmark, buf, NS_BOX, t[1], 0, { end_row = t[2], end_col = #line, hl_group = t[3], hl_eol = true, priority = 40 })
  end
  for _, o in ipairs(msg.open or {}) do -- a command still running: its box goes on growing
    local box = { mark = api.nvim_buf_set_extmark(buf, NS_BOX, o.top, 0, {}), rows = o.rows, part = false, tint = "SgtrBoxRun" }
    cs.boxes[tostring(o.id)] = box
    box_tint(buf, box)
  end
  cs.loading = false
  local queued = cs.queue
  cs.queue = {}
  for _, q in ipairs(queued) do
    if not nn(q.seq) or q.seq > (msg.upto or 0) then render(n, q) end
  end
  for _, w in ipairs(api.nvim_list_wins()) do
    if api.nvim_win_get_buf(w) == buf then pcall(api.nvim_win_set_cursor, w, { api.nvim_buf_line_count(buf), 0 }) end
  end
end

--- a line or a box message for SGTR: to its objective's history (msg.o; none: the history SGTR shows now)
local function route(msg)
  local n = nn(msg.o) and msg.o or shown()
  local buf, cs = S.chats[n], S.cs[n]
  if not (valid_buf(buf) and cs) then return end -- not opened yet: its history comes when it is
  if cs.loading then cs.queue[#cs.queue + 1] = msg; return end
  render(n, msg)
end

local chat_buf -- (below: it needs the input's keys)

--- a note in the history SGTR shows now (not kept)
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

local function status_of(n)
  local st = S and S.docs.objs and S.docs.objs.status
  return type(st) == "table" and st[tostring(n)] or nil
end

-- SGTR's and LLM's headers as chips: {text, "Mid" | "Dark" | "Bar", shrinks}; the Bar runs on to the window's edge
local function main_chips()
  local st = S and S.state or {}
  local cy = nn(st.cyc) and st.cyc or nil
  local cmd = running_cmd()
  local cur = current() or 0
  local n = shown()
  local rest = {}
  local mid
  local work = cy and ("● o" .. tostring(cy.n) .. " · it " .. tostring(cy.k) .. " · turn " .. tostring(cy.turn) .. "/"
    .. tostring(cy.turns) .. " · " .. tostring(cy.phase)) or nil
  local cmd_text = cmd and ((cmd.secret and "🔒 " or "⌨ ") .. tostring(cmd.kind) .. " · " .. short(cmd.cmd, 40)
    .. (cmd.secret and " · secret" or (cmd.waiting and " · input?" or ""))) or nil
  if n ~= 0 and n ~= cur then -- another objective's history
    mid = "◇ o" .. n .. " · " .. tostring(status_of(n) or "?") .. " · history"
    if nn(st.pending) then rest[#rest + 1] = "❓ o" .. cur .. " waits for you"
    elseif cmd_text then rest[#rest + 1] = "o" .. cur .. " " .. cmd_text
    elseif work then rest[#rest + 1] = work end
  elseif nn(st.pending) then
    mid = st.pending.kind == "approve" and "❓ y/n/a" or "❓ answer"
  elseif cmd_text then
    mid = cmd_text
    if work then rest[#rest + 1] = work end
  elseif st.awaiting then
    mid = "◆ new objective"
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
  local repo = nn(st.repo) and st.repo or nil
  if repo then rest[#rest + 1] = tostring(repo.name) .. (nn(repo.branch) and repo.branch ~= "" and (" @" .. repo.branch) or "") end
  if (st.jobs or 0) > 0 then rest[#rest + 1] = st.jobs .. " queued" end
  if st.auto_yes then rest[#rest + 1] = "AUTO-YES" end
  if not joined() then rest[#rest + 1] = "🌐 off" end
  return { { mid, "Mid" }, { power_text(), "Dark" }, { table.concat(rest, " · "), "Bar", true } }
end

local function llm_chips()
  local st = S and S.state or {}
  local l = type(st.llm) == "table" and st.llm or {}
  if not l.up then return { { "no LLM answers on :" .. tostring(l.port or "?") .. " (=== commands and keys work)", "Mid", true } } end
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
  return "%#Sgtr" .. color .. "Badge# " .. esc(badge) .. " %#Sgtr" .. color .. "Bar# " .. esc(fit(text, math.max(1, room)))
end

--- A header of chips after the badge (see main_chips); the part that shrinks takes what the others leave.
local function chips(color, badge, parts, w)
  local head = " " .. badge .. " "
  local fixed = fn.strdisplaywidth(head)
  for _, p in ipairs(parts) do
    if p[1] ~= "" and not p[3] then fixed = fixed + fn.strdisplaywidth(" " .. p[1] .. " ") end
  end
  local out, last = { "%#Sgtr" .. color .. "Badge#" .. esc(head) }, "Badge"
  for _, p in ipairs(parts) do
    if p[1] ~= "" then
      local text = p[3] and fit(p[1], math.max(1, api.nvim_win_get_width(w) - fixed - 2)) or p[1]
      out[#out + 1] = "%#Sgtr" .. color .. p[2] .. "# " .. esc(text) .. " "
      last = p[2]
    end
  end
  if last ~= "Bar" then out[#out + 1] = "%#Sgtr" .. color .. "Bar#" end
  return table.concat(out)
end

local function refresh_bars()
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
    -- OBJECTIVE ◆ o3 <title> · <status>   (◇: an objective you look at, not the current one)
    local c = S.card or {}
    local cur = nn(c.n) and c.n == st.current
    vim.wo[w].winbar = chips("Obj", "OBJECTIVE", {
      { nn(c.n) and ((cur and "◆ o" or "◇ o") .. tostring(c.n) .. " " .. tostring(c.title or "")) or "no objective yet", "Mid", true },
      { nn(c.status) and tostring(c.status) or "", "Dark" },
    }, w)
  end
  w = S.wins.objs
  if valid_win(w) then
    vim.wo[w].winbar = chips("List", "OBJECTIVES", {
      { tostring(st.space or ""), "Mid", true },
      { tostring(S.objs_total or 0), "Dark" },
    }, w)
  end
  w = S.wins.graph
  if valid_win(w) then
    local g = S.graph or {}
    vim.wo[w].winbar = chips("Graph", "GRAPH", {
      { nn(g.n) and (tostring(st.space or "") .. ":o" .. tostring(g.n)) or "", "Mid", true },
      { tostring(g.count or 0) .. ((nn(g.src) and g.src ~= "") and (" · " .. g.src) or ""), "Dark" },
    }, w)
  end
end

-- ---------------------------------------------------------------- the input
local function prompt_hl(buf)
  local st = S and S.state or {}
  local n = S and S.chatn[buf] or 0
  local cur = current() or 0
  local cmd = running_cmd()
  local live = n == 0 or n == cur
  if nn(st.pending) and live then return "SgtrPromptAsk" end
  if cmd and (n == 0 or n == cmd.o) then return "SgtrPromptCmd" end
  if st.awaiting and live then return "SgtrPromptObj" end
  if not live then return "SgtrPromptOld" end
  return "SgtrPrompt"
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
  if not (S and S.job) then return notify("not running (:Sgtr)", vim.log.levels.WARN) end
  if n == nil then n = shown() end
  send({ t = "input", text = text, o = n ~= 0 and n or nil })
end

--- a line typed in SGTR under objective n's history
local function on_line(n, text)
  local cmd = running_cmd()
  if cmd and (n == 0 or n == cmd.o) and not vim.startswith(vim.trim(text or ""), "===") then
    return send({ t = "cmdin", text = text or "" }) -- the running command's input (an empty line too)
  end
  submit(text, n)
end

--- <C-c>: interrupt the running command; else stop after this turn
local function interrupt()
  if running_cmd() then return send({ t = "cmdin", signal = "int" }) end
  send({ t = "cancel" })
end

--- a password prompt (the command's terminal stopped echoing): ask with hidden input
local function ask_secret()
  local cmd = running_cmd()
  if not (cmd and cmd.secret) or S.secret_asking then return end
  S.secret_asking = true
  vim.schedule(function()
    local ok, s = pcall(fn.inputsecret, "🔒 " .. short(cmd.cmd, 50) .. " asks for a secret (Esc: not now): ")
    if S then S.secret_asking = false end
    if ok and s and s ~= "" then send({ t = "cmdin", text = s }) end
  end)
end

-- ---------------------------------------------------------------- layout
local function pane_opts(w, wrap)
  vim.wo[w].wrap = wrap
  vim.wo[w].number, vim.wo[w].relativenumber, vim.wo[w].list = false, false, false
  vim.wo[w].signcolumn, vim.wo[w].foldcolumn = "no", "0"
  vim.wo[w].cursorline = false
end

local function chat_opts(w)
  pane_opts(w, true)
  vim.wo[w].breakindent, vim.wo[w].breakindentopt = true, "shift:2" -- a wrapped box row stays inside the box
  vim.wo[w].winhighlight = "WinBar:SgtrMainBar,WinBarNC:SgtrMainBar"
end

local function frac(v, default, whole)
  local x = tonumber(v) or default
  return x < 1 and math.floor(whole * x) or math.floor(x)
end

local function sizes()
  if not (S and in_tab()) then return end
  local avail = vim.o.lines - vim.o.cmdheight - 1
  local h = math.max(6, math.min(frac(vim.g.sgtr_bottom_height, 0.4, avail), avail - 10))
  local cols = vim.o.columns
  for _, key in ipairs(BOTTOM) do
    local w = S.wins[key]
    if valid_win(w) then pcall(api.nvim_win_set_height, w, h); vim.wo[w].winfixheight = true end
  end
  if valid_win(S.wins.log) then pcall(api.nvim_win_set_width, S.wins.log, frac(vim.g.sgtr_llm_width, 0.34, cols)) end
  if valid_win(S.wins.iface) then pcall(api.nvim_win_set_width, S.wins.iface, frac(vim.g.sgtr_iface_width, 0.26, cols)) end
  if valid_win(S.wins.card) then pcall(api.nvim_win_set_width, S.wins.card, frac(vim.g.sgtr_card_width, 0.55, cols)) end
  local top = avail - h - 1
  if valid_win(S.wins.objs) then
    local n = valid_buf(S.bufs.objs) and api.nvim_buf_line_count(S.bufs.objs) or 3
    local want = vim.g.sgtr_objs_height and frac(vim.g.sgtr_objs_height, 0.35, top) or math.min(n, math.floor(top * 0.35))
    vim.wo[S.wins.objs].winfixheight = false
    pcall(api.nvim_win_set_height, S.wins.objs, math.max(3, want))
    vim.wo[S.wins.objs].winfixheight = true
  end
end

--- SGTR's window shows the history of shown()
local function show_chat()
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

local function layout()
  if not S then return end
  if not (S.tab and api.nvim_tabpage_is_valid(S.tab)) then
    vim.cmd("tabnew")
    S.tab = api.nvim_get_current_tabpage()
    local scratch = api.nvim_get_current_buf()
    local w = api.nvim_get_current_win()
    api.nvim_win_set_buf(w, S.bufs.card)
    if api.nvim_buf_get_name(scratch) == "" and scratch ~= S.bufs.card then pcall(api.nvim_buf_delete, scratch, { force = true }) end
    S.wins = { card = w }
  end
  if not in_tab() then return end
  local W = S.wins
  for _, key in ipairs({ "card", "objs", "graph", "chat", "log", "iface" }) do
    if W[key] and not win_in_tab(W[key]) then W[key] = nil end
  end
  if not W.card then
    W.card = api.nvim_open_win(S.bufs.card, false, valid_win(W.objs) and { split = "left", win = W.objs } or { split = "above", win = -1 })
  end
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
  if not W.objs then W.objs = api.nvim_open_win(S.bufs.objs, false, { split = "right", win = W.card }) end
  if not W.graph then W.graph = api.nvim_open_win(S.bufs.graph, false, { split = "below", win = W.objs }) end
  chat_opts(W.chat)
  for _, key in ipairs({ "log", "iface" }) do
    local w = W[key]
    if valid_win(w) then
      pane_opts(w, true)
      vim.wo[w].winhighlight = ("WinBar:Sgtr%s,WinBarNC:Sgtr%s"):gsub("%%s", COLOR[key] .. "Bar")
    end
  end
  for key, color in pairs({ card = "Obj", objs = "List", graph = "Graph" }) do
    local w = W[key]
    pane_opts(w, key ~= "objs")
    vim.wo[w].linebreak, vim.wo[w].breakindent = true, true
    vim.wo[w].cursorline = key ~= "card"
    vim.wo[w].winhighlight = ("WinBar:Sgtr%sBar,WinBarNC:Sgtr%sBar"):format(color, color)
  end
  show_chat()
  sizes()
  refresh_bars()
end

local function refresh()
  if not S then return end
  if in_tab() then layout() else refresh_bars() end
end

-- ---------------------------------------------------------------- the three documents
--- lines, highlight spans [row, start, end, group], and edge chips per row ({[label, value, state]…} at the right)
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
        local edge = "SgtrEdge" .. tostring(c[3] or "Old")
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

--- put OBJECTIVES' cursor on objective n (when you are not in that pane)
local function objs_cursor(n, force)
  local w = S.wins.objs
  if not (valid_win(w) and n and S.docs.objs) or (api.nvim_get_current_win() == w and not force) then return end
  for row, r in pairs(S.docs.objs.rows or {}) do
    if type(r) == "table" and r.n == n then pcall(api.nvim_win_set_cursor, w, { tonumber(row) + 1, 0 }) end
  end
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
    ask_secret()
  else
    vim.cmd("stopinsert")
  end
end

local ORDER = { "card", "objs", "graph", "chat", "log", "iface" }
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

--- run fn in your tab (the one you came from; a new one if there is none)
local function in_user_tab(f)
  if not M.back() then vim.cmd("stopinsert"); vim.cmd("tabnew") end
  f()
end

local function repo_root()
  local r = S and S.state and nn(S.state.repo) and S.state.repo.root
  return nn(r) and r or nil
end

local function open_file(rel)
  local root = repo_root()
  if not root then return end
  in_user_tab(function() vim.cmd("edit " .. fn.fnameescape(root .. "/" .. rel)) end)
end

function M.diff()
  local root = repo_root()
  if not root then return notify("no repository yet", vim.log.levels.WARN) end
  local out = fn.systemlist({ "git", "-C", root, "diff", "HEAD" })
  local new = fn.systemlist({ "git", "-C", root, "ls-files", "--others", "--exclude-standard" })
  if vim.v.shell_error == 0 and #new > 0 then
    table.insert(out, 1, "# untracked: " .. table.concat(new, " "))
  end
  if #out == 0 then return notify("no changes against HEAD in " .. root) end
  in_user_tab(function()
    vim.cmd("new")
    local b = api.nvim_get_current_buf()
    vim.bo[b].buftype, vim.bo[b].bufhidden, vim.bo[b].swapfile = "nofile", "wipe", false
    api.nvim_buf_set_lines(b, 0, -1, false, out)
    vim.bo[b].filetype, vim.bo[b].modifiable = "diff", false
    pcall(api.nvim_buf_set_name, b, "sgtr://diff " .. fn.fnamemodify(root, ":t"))
  end)
end

-- ---------------------------------------------------------------- which objective the panes show
--- OBJECTIVE, SGTR and GRAPH show objective n (nil: the current one, and they follow it)
local function set_view(n)
  if not S then return end
  if n == current() then n = nil end
  S.sview = n
  if S.view_sent ~= (n or 0) then
    S.view_sent = n or 0
    send({ t = "op", op = "view", n = n })
  end
  show_chat()
  refresh_bars()
end

local view_timer
local function view_soon() -- OBJECTIVES' cursor moved
  if view_timer then view_timer:stop() end
  view_timer = vim.defer_fn(function()
    view_timer = nil
    local r = S and row_of("objs")
    if r and nn(r.n) then set_view(r.n) end
  end, 120)
end

local function view(n)
  if not (S and n) then return end
  set_view(n)
  objs_cursor(n, true)
end

-- ---------------------------------------------------------------- backend messages
local function on_doc(key, msg)
  local buf = S.bufs[key]
  if not valid_buf(buf) then return end
  S.docs[key] = msg
  set_doc(buf, msg.lines, msg.hls, msg.rows)
  if key == "card" then
    S.card = { n = msg.n, title = msg.title, status = msg.status }
  elseif key == "graph" then
    S.graph = { n = msg.n, count = msg.count, src = msg.src }
  elseif key == "objs" then
    S.objs_total = msg.total
    local cur = nn(msg.cur) and msg.cur or nil
    if cur ~= S.objs_cur then
      S.objs_cur = cur
      if not S.sview then objs_cursor(cur) end
    end
    if in_tab() then sizes() end
  end
  refresh_bars()
end

local function on_state(msg)
  local was_joined = joined()
  local old = S.state or {}
  local old_cmd = nn(old.cmd) and old.cmd or nil
  S.state = msg
  local cur = current()
  if cur ~= S.last_cur then -- ==== or a goto: the panes follow the new current objective
    S.last_cur, S.sview, S.view_sent = cur, nil, nil
    show_chat()
    objs_cursor(cur)
  end
  local cmd = running_cmd()
  if cmd and cmd.secret and not (old_cmd and old_cmd.secret and old_cmd.id == cmd.id) then
    if in_tab() and api.nvim_get_current_win() == S.wins.chat then
      ask_secret()
    else
      notify("`" .. short(cmd.cmd, 50) .. "` asks for a password: sgtrk, then type it (hidden)", vim.log.levels.WARN)
    end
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
  elseif msg.t == "box" then
    route(msg)
  elseif msg.t == "hist" then
    on_hist(msg)
  elseif msg.t == "state" then
    on_state(msg)
  elseif msg.t == "card" then
    on_doc("card", msg)
  elseif msg.t == "objs" then
    on_doc("objs", msg)
  elseif msg.t == "graph" then
    on_doc("graph", msg)
  elseif msg.t == "ask" then
    local what = (msg.kind == "approve" and "approve " or "asks: ") .. tostring(msg.text or "")
    if in_tab() then
      set_view(nil) -- the question is the current objective's: SGTR shows it
      if api.nvim_get_current_win() ~= S.wins.chat then M.focus("chat") end
    else
      notify(what .. "  (sgtrk: answer in its tab, or :SgtrAsk <answer>)", vim.log.levels.WARN)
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
  for _, cs in pairs(S.cs) do -- nothing more comes: a history still loading shows what it has
    cs.loading = false
  end
  chat_note("sgtr stopped (exit " .. tostring(code) .. "). :Sgtr restarts it.", code == 0 and "Comment" or "ErrorMsg")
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
  vim.keymap.set("n", ".", function() set_view(nil); objs_cursor(current(), true) end, o)
end

--- the panes' keys (not the input's: there n, c, x, d … stay Vim's)
local function pane_keys(b)
  nav_keys(b)
  local o = { buffer = b, silent = true, nowait = true }
  vim.keymap.set("n", "n", function() submit("====", 0); M.focus("chat") end, o)
  vim.keymap.set("n", "c", function() submit("===c") end, o)
  vim.keymap.set("n", "x", function() submit("===x") end, o)
  vim.keymap.set("n", "s", function() submit("===s") end, o)
  vim.keymap.set("n", "d", function() submit("===d") end, o)
  vim.keymap.set("n", "D", function() M.diff() end, o)
  vim.keymap.set("n", "r", function() send({ t = "op", op = "refresh" }) end, o)
  vim.keymap.set("n", "/", function()
    vim.ui.input({ prompt = "recall (all repos): " }, function(q) if q then submit("===r " .. q) end end)
  end, o)
end

local function doc_cr(key)
  return function()
    local r = row_of(key)
    if not r then return end
    if nn(r.file) then return open_file(r.file) end
    if nn(r.n) then
      if key == "objs" then
        set_view(r.n)
        if r.n ~= current() then send({ t = "op", op = "goto", n = r.n }) end
        M.focus("chat")
      else
        view(r.n)
      end
    end
  end
end

--- SGTR's buffer for objective n (0: before the first objective): a prompt buffer; its history comes from the backend
chat_buf = function(n)
  n = n or 0
  local b = S.chats[n]
  if valid_buf(b) then return b end
  b = api.nvim_create_buf(false, true)
  vim.bo[b].buftype = "prompt"
  vim.bo[b].bufhidden = "hide"
  vim.bo[b].filetype = "sgtrchat"
  pcall(api.nvim_buf_set_name, b, n == 0 and "sgtr://chat" or ("sgtr://chat/o" .. n))
  fn.prompt_setprompt(b, PROMPT)
  fn.prompt_setcallback(b, function(text)
    vim.schedule(function() -- the typed line leaves the buffer: the backend shows it (or the command's terminal)
      local last = api.nvim_buf_line_count(b)
      for i = last - 1, math.max(1, last - 40), -1 do
        if api.nvim_buf_get_lines(b, i - 1, i, false)[1] == PROMPT .. text then
          api.nvim_buf_set_lines(b, i - 1, i, false, {})
          break
        end
      end
    end)
    on_line(n, text)
  end)
  fn.prompt_setinterrupt(b, interrupt)
  nav_keys(b)
  vim.keymap.set("i", "<C-d>", function()
    local cmd = running_cmd()
    if cmd and (n == 0 or n == cmd.o) then send({ t = "cmdin", eof = true }); return "" end
    return "<C-d>"
  end, { buffer = b, expr = true, silent = true, desc = "end of the running command's input" })
  S.chats[n], S.chatn[b] = b, n
  S.cs[n] = { loading = n > 0 and S.job ~= nil, queue = {}, boxes = {} }
  if S.cs[n].loading then send({ t = "op", op = "hist", n = n }) end
  return b
end

local function create_buffers()
  local bufs = {}
  for key, ft in pairs({ log = "sgtrlog", iface = "sgtriface", card = "sgtrcard", objs = "sgtrobjs", graph = "sgtrgraph" }) do
    local b = api.nvim_create_buf(false, true)
    vim.bo[b].bufhidden = "hide"
    vim.bo[b].filetype = ft
    vim.bo[b].modifiable = false
    pcall(api.nvim_buf_set_name, b, "sgtr://" .. (({ log = "llm", card = "objective", objs = "objectives" })[key] or key))
    bufs[key] = b
  end
  nav_keys(bufs.log)
  nav_keys(bufs.iface)
  for _, key in ipairs({ "card", "objs", "graph" }) do
    pane_keys(bufs[key])
    vim.keymap.set("n", "<CR>", doc_cr(key), { buffer = bufs[key], silent = true, nowait = true })
  end
  for key, text in pairs({ card = " OBJECTIVE — waiting for singletron…", objs = " OBJECTIVES", graph = " GRAPH" }) do
    vim.bo[bufs[key]].modifiable = true
    api.nvim_buf_set_lines(bufs[key], 0, -1, false, { text })
    vim.bo[bufs[key]].modifiable = false
  end
  return bufs
end

-- ---------------------------------------------------------------- lifecycle
local function normalize_args(args)
  args = args or vim.g.sgtr_args or {}
  if type(args) == "string" then args = vim.split(args, "%s+", { trimempty = true }) end
  local out = {}
  for _, a in ipairs(args) do
    a = tostring(a)
    if a:match("^[%%~$]") or a:match("^#%d*$") then a = native(fn.expand(a)) end -- :Sgtr -f % · :Sgtr ~/src/proj
    out[#out + 1] = a
  end
  -- "--port gml8" (or gml8:<name>): the LLM service gml8 provides, found on its bus; none up: g:LMSH_PORT, else 8080
  local ok, bus = pcall(function()
    return package.loaded.gml8bus or dofile(fn.fnamemodify(SCRIPT_DIR, ":h") .. "/gmlama/gml8bus.lua")
  end)
  if ok and type(bus) == "table" and bus.resolve_args then out = bus.resolve_args(out, { by = "sgtr" }) end
  return out
end

--- where singletron works: g:sgtr_repo, else the git folder of the current file, else of Neovim's cwd
local function repo_dir()
  if vim.g.sgtr_repo then return native(fn.fnamemodify(fn.expand(vim.g.sgtr_repo), ":p")) end
  local f = api.nvim_buf_get_name(0)
  local dir = (f ~= "" and vim.bo.buftype == "") and fn.fnamemodify(f, ":p:h") or fn.getcwd()
  if fn.isdirectory(dir) == 0 then dir = fn.getcwd() end
  local root = fn.systemlist({ "git", "-C", dir, "rev-parse", "--show-toplevel" })[1]
  if vim.v.shell_error == 0 and root and root ~= "" then return native(root) end
  return dir
end

function M.start(args, opts)
  opts = opts or {}
  if S and S.job then
    if opts.show ~= false then M.toggle() end
    return
  end
  args = normalize_args(args)
  local py = vim.g.sgtr_python or (fn.has("win32") == 1 and fn.executable("python") == 1 and "python" or "python3")
  local cmd = { py, "-u", SCRIPT_DIR .. "/sgtr.py" }
  vim.list_extend(cmd, args)
  local cwd = repo_dir()
  local old = S
  S = { bufs = old and old.bufs or create_buffers(), wins = old and old.wins or {}, tab = old and old.tab, state = {},
    docs = {}, card = {}, graph = {}, objs_total = 0, cwd = cwd, chats = {}, chatn = {}, cs = {},
    prev_tab = old and old.prev_tab or api.nvim_get_current_tabpage(), anchor = old and old.anchor or api.nvim_get_current_win() }
  if not in_tab() then S.prev_tab, S.anchor = api.nvim_get_current_tabpage(), api.nvim_get_current_win() end
  local inet_dir = native(vim.g.inet_dir and fn.expand(vim.g.inet_dir) or (fn.fnamemodify(SCRIPT_DIR, ":h") .. "/inet"))
  S.job = fn.jobstart(cmd, { cwd = cwd, env = { INET_DIR = inet_dir, PYTHONIOENCODING = "utf-8" },
    on_stdout = on_stdout, on_stderr = on_stderr, on_exit = on_exit })
  if S.job <= 0 then
    S.job = nil
    notify("cannot start " .. table.concat(cmd, " "), vim.log.levels.ERROR)
  end
  if old and old.chats then -- a restart: the histories load again from the new backend
    if valid_win(S.wins.chat) then api.nvim_win_set_buf(S.wins.chat, chat_buf(0)) end
    for _, b in pairs(old.chats) do
      if valid_buf(b) then pcall(api.nvim_buf_delete, b, { force = true }) end
    end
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
    vim.defer_fn(function() pcall(fn.jobstop, job) end, 4000) -- time to save where the work stands
  end
  if S.tab and api.nvim_tabpage_is_valid(S.tab) and #api.nvim_list_tabpages() > 1 then
    M.back()
    pcall(function() vim.cmd("tabclose " .. api.nvim_tabpage_get_number(S.tab)) end)
  end
  for _, b in pairs(S.bufs) do
    if valid_buf(b) then pcall(api.nvim_buf_delete, b, { force = true }) end
  end
  for _, b in pairs(S.chats or {}) do
    if valid_buf(b) then pcall(api.nvim_buf_delete, b, { force = true }) end
  end
  S = nil
end

function M.status() return S and S.job and S.state.net or nil end
function M.running() return S ~= nil and S.job ~= nil end
M._session = function() return S end

local cmd = api.nvim_create_user_command
cmd("Sgtr", function(o)
  if #o.fargs > 0 and not (S and S.job) then return M.start(o.fargs) end
  if #o.fargs > 0 then notify("already running in " .. tostring(repo_root() or S.cwd) .. " (:SgtrQuit first)", vim.log.levels.WARN) end
  M.toggle()
end, { nargs = "*", complete = "file", desc = "Start singletron (sgtr) / go to its tab / back" })
cmd("SgtrToggle", function() M.toggle() end, { desc = "Go to the sgtr tab / back" })
cmd("SgtrAsk", function(o) M.ask(o.args) end, { nargs = "+", desc = "Type into sgtr: request, steering, answer, ===" })
cmd("SgtrNew", function(o)
  if o.args ~= "" then return M.ask("==== " .. o.args) end
  if not ensure_started() then return end
  submit("====") -- the next line typed in SGTR is the new objective
  M.show()
end, { nargs = "*", desc = "A new objective (====): with text, or the next line typed in SGTR" })
cmd("SgtrContinue", function(o) M.ask(vim.trim("===c " .. o.args)) end, { nargs = "*", desc = "Continue the objective (===c)" })
cmd("SgtrStop", function() submit("===x") end, { desc = "Stop after this turn (===x)" })
cmd("SgtrDiff", function() M.diff() end, { desc = "The repository's diff against HEAD in your tab" })
cmd("SgtrQuit", M.quit, { desc = "Stop sgtr" })

if vim.g.sgtr_toggle_key then
  vim.keymap.set({ "n", "i", "t" }, vim.g.sgtr_toggle_key, function()
    if fn.mode() == "t" or fn.mode() == "i" then vim.cmd("stopinsert") end
    M.toggle()
  end, { silent = true, desc = "sgtr tab: go / back" })
end

local aug = api.nvim_create_augroup("sgtr", { clear = true })
api.nvim_create_autocmd("VimResized", { group = aug, callback = function() if in_tab() then sizes() end end })
api.nvim_create_autocmd("TabEnter", { group = aug, callback = function() if in_tab() then layout() end end })
api.nvim_create_autocmd("TabClosed", { group = aug, callback = function()
  if S and S.tab and not api.nvim_tabpage_is_valid(S.tab) then S.tab, S.wins = nil, {} end
end })
api.nvim_create_autocmd("VimLeavePre", { group = aug, callback = function() if S and S.job then send({ t = "quit" }) end end })
api.nvim_create_autocmd("WinEnter", { group = aug, callback = function()
  if S and in_tab() and api.nvim_get_current_win() ~= S.wins.chat and fn.mode() == "i" then vim.cmd("stopinsert") end
end })
api.nvim_create_autocmd("CursorMoved", { group = aug, callback = function(ev)
  if S and S.job and ev.buf == S.bufs.objs then view_soon() end
end })
api.nvim_create_autocmd("WinClosed", { group = aug, callback = function(ev)
  if not S then return end
  local w = tonumber(ev.match)
  for key, x in pairs(S.wins) do if x == w then S.wins[key] = nil end end
end })

package.loaded.sgtr = M

-- ---------------------------------------------------------------- Intelligence Network
do
  local dir = vim.g.inet_dir and fn.expand(vim.g.inet_dir) or (fn.fnamemodify(SCRIPT_DIR, ":h") .. "/inet")
  local ok, inet = pcall(function() return package.loaded.inet or dofile(dir .. "/inet.lua") end)
  if ok and type(inet) == "table" then
    inet.register_agent("sgtr", {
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

-- `:source sgtr.lua` (sgtr1) starts sgtr and opens its tab, unless g:sgtr_no_autostart is set.
if MODNAME == nil and not vim.g.sgtr_no_autostart then M.start() end

return M
