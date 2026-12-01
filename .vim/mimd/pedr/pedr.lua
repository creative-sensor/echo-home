-- pedr.lua: Neovim frontend of pedr, pedrive's redundancy manager (requires Neovim >= 0.10).
-- Loaded through ~/echo-home/.vim/mimd/vimpage_pedr (pedr1 · pedrk).
--
-- The agent (pedr.py, same folder; engine pedr_core.py) knows every content of pedrive's extents (DATUM_XXXX drives)
-- by its sha256: an ENTRY, with its REPLICAS (<extent>/<path>), verified by pedr itself or only claimed by an index.
-- It scans a drive when it is plugged in, hashes, verifies, copies to another device (read back from the medium),
-- repairs corrupt copies, and says which drive to plug in for the rest.
--
-- pedr has its own tab page:
--     ┌─ PFI pfi.yson.yaml UNDER 2 1DISK 2 OK 30 37 ┬─ ENTRY c67ba71895 Pictures/trip/b.jpg ── 2/2 ─┐
--     │  1 # sample …                                │ ---- ENTRY ----  sha256, names, size, copies    │  top: the
--     │  2 8423ed89…: {"pfi":["DATUM_TST1/…   OK  2/2│ ---- REPLICAS ---- ✔ DATUM_TST1 fake-disk-A …   │  index file
--     │  3 e1eda2cc…: {"pfi":["DATUM_TST2/…UNDER  1/2│ ---- PROBLEMS / NEXT / HISTORY ----            │  itself, one
--     │  4 3b90c759…: {"pfi":["DATUM_TST1/…  OLD  0/2├─ EXTENTS ─────────────────────────── 🔌4 ──┤  line per
--     │ …                                            │  DATUM_TST1 ▕███░░░▏  466G  7 files    ON 23G│  sha256, and
--     │                                              │  DATUM_GRXX ▕██████▏  873G  …    OFF 2025-10-12│  the entry
--     ├─ PEDR ○ idle · ⚡ :8080 ─┬─ LLM ─────────────┴──────────────────┬─ IFACE ─────────────────────┤  under the
--     │ actions, chat; input last│ pedr's own LLM output                 │ the network (while joined)  │  cursor
--     └──────────────────────────┴───────────────────────────────────────┴─────────────────────────────┘
--
--   :Pedr [args]       start (backend args from g:pedr_args) / go to the pedr tab / back to your tab (pedr1, pedrk)
--   :PedrAsk <text>    a request without going to the tab · :PedrFilter <words> · :PedrScan [EXTENT] · :PedrPlan
--   :PedrSync          store the volume's new and changed folders on extents · :PedrCancel · :PedrQuit
--   :InetJoin pedr / :InetLeave pedr
--
-- Options: g:pedr_python, g:pedr_args (list), g:pedr_home (~/echo-home/agilite/pedrive), g:pedr_memory
--          (~/echo-home/memory/pedr), g:pedr_pfi (<home>/pfi.yson.yaml), g:pedr_pfi_width (0.5),
--          g:pedr_bottom_height (rows or a fraction; 0.3), g:pedr_llm_width (0.34), g:pedr_iface_width (0.26),
--          g:pedr_ext_height (rows or a fraction of the right column; default: its lines, ≤ 45%), g:pedr_toggle_key,
--          g:pedr_no_autostart. Environment: $PEDRIVE_BASEDIR (else /run/media/$USER, /mnt/chromeos/removable,
--          macOS /Volumes: drives probed as mkfs.pedrive does) and $PEDR_XBASE (a second place, e.g. a test bed),
--          $PEDRIVE_VOLUME (the volume a sync stores), all read by the backend at start.
-- In the tab: <Tab>/<S-Tab> next/previous pane · q back to your tab · i the input · <C-c> cancel.
-- PFI:     pfi.yson.yaml itself, your file (edit, :w — pedr reads it back; while it has unsaved edits pedr does not
--          write it) · the cursor picks the entry · <CR> ENTRY · ]] / [[ next / previous entry at risk (BAD LOST
--          UNDER 1LOC MVER), or matching the filter (===f, :PedrFilter).
-- ENTRY:   v verify (the replica under the cursor, else all) · c copy · C choose the target · R repair · o fetch ·
--          m note (memo) · # copies wanted · x forget the replica under the cursor · y yank the sha256 · a ask ·
--          <CR> on a line of VERSIONS: that version (ENTRY and the PFI cursor go to it).
-- EXTENTS: s scan · v hash its unhashed files · S scrub it · a adopt (an id in .pedrive; a bare DATUM folder becomes
--          an extent) · + its line in extents.yaml · d device · L location · <CR> its entries (]] / [[ in PFI).
-- Edge chips (label + value, the value in the label's colours inverted): PFI  OK 2/2 · MVER (OK's colours: the latest
--          of several versions found at its path; the others are OLD) · UNDER · BAD · LOST
--          (faint) · OLD (grey) · 1DISK (copies on one disk) · 1LOC (devices enough, all at one location); EXTENTS  ON <free> · OFF <last seen> (faint) · ID ≠ /
--          DUP 2 / WID ≠ (a drive pedr must not trust) · MARKER ✗ (a DATUM folder without .pedrive).

local MODNAME = ...

do -- sourced again: a running pedr keeps its session (only its tab is shown); a stopped one gives way to this load
  local old = package.loaded.pedr
  if MODNAME == nil and type(old) == "table" then
    if type(old.running) == "function" and old.running() then
      if not vim.g.pedr_no_autostart then old.show() end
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
local NS = api.nvim_create_namespace("pedr")
local NS_PFI = api.nvim_create_namespace("pedr_pfi")
local NS_ENTRY = api.nvim_create_namespace("pedr_entry")
local NS_EXT = api.nvim_create_namespace("pedr_ext")
local NS_PROMPT = api.nvim_create_namespace("pedr_prompt")
local PROMPT_CHIP = " PEDR " -- PedrPrompt, then a space before the input
local PROMPT = PROMPT_CHIP .. " "
local BOTTOM = { "chat", "log", "iface" }
local BADGE = { chat = "PEDR", log = "LLM", iface = "IFACE" }
local COLOR = { chat = "Main", log = "Llm", iface = "Iface" }
local EDGE = { OK = "Up", MVER = "Up", UNDER = "Warn", ["1LOC"] = "Loc", BAD = "Bad", LOST = "Lost", OLD = "Old" }
local RISK = { BAD = true, LOST = true, UNDER = true, ["1LOC"] = true, MVER = true }
local S -- the session; nil when not running

-- ---------------------------------------------------------------- highlights (gruvbox-ish, light and dark)
local function set_hl()
  local d = function(name, spec) spec.default = true; api.nvim_set_hl(0, name, spec) end
  local light = vim.o.background == "light"
  local P = light and {
    Main = { bar = "#e6e9c0", fg = "#3c3a0a", badge = "#79740e", on = "#fbf1c7", cbar = 230, cfg = 58, cb = 100, con = 230,
      mid = "#baba79", mfg = "#2a2806", cmid = 144, cmfg = 58 },
    Llm = { bar = "#cadbea", fg = "#0b2e3a", badge = "#076678", on = "#fbf1c7", cbar = 153, cfg = 23, cb = 24, con = 230,
      mid = "#7cacbc", mfg = "#08242e", cmid = 109, cmfg = 23 },
    Iface = { bar = "#e7cfdc", fg = "#3a1530", badge = "#8f3f71", on = "#fbf1c7", cbar = 225, cfg = 53, cb = 96, con = 230 },
    Pfi = { bar = "#d5e6d3", fg = "#1d3b2a", badge = "#427b58", on = "#fbf1c7", cbar = 194, cfg = 22, cb = 29, con = 230,
      mid = "#9cc3a4", mfg = "#10261a", cmid = 108, cmfg = 22 },
    Entry = { bar = "#f6dcc4", fg = "#4a2205", badge = "#af3a03", on = "#fbf1c7", cbar = 223, cfg = 52, cb = 130, con = 230,
      mid = "#da9b76", mfg = "#3a1a04", cmid = 173, cmfg = 52 },
    Ext = { bar = "#f2e5bc", fg = "#5a4209", badge = "#b57614", on = "#fbf1c7", cbar = 230, cfg = 94, cb = 136, con = 230,
      mid = "#dab979", mfg = "#3d2c05", cmid = 180, cmfg = 58 },
  } or {
    Main = { bar = "#32361a", fg = "#e0e8b0", badge = "#b8bb26", on = "#1d2021", cbar = 58, cfg = 187, cb = 142, con = 234,
      mid = "#5a5e1e", mfg = "#f0f4c8", cmid = 58, cmfg = 230 },
    Llm = { bar = "#2a3b48", fg = "#d5e4ee", badge = "#83a598", on = "#1d2021", cbar = 17, cfg = 189, cb = 109, con = 234,
      mid = "#455b60", mfg = "#e4eff6", cmid = 66, cmfg = 195 },
    Iface = { bar = "#43304a", fg = "#f0d8e8", badge = "#d3869b", on = "#1d2021", cbar = 53, cfg = 225, cb = 175, con = 234 },
    Pfi = { bar = "#263b30", fg = "#cfe8d0", badge = "#8ec07c", on = "#1d2021", cbar = 22, cfg = 194, cb = 108, con = 234,
      mid = "#456b52", mfg = "#e6f4e2", cmid = 65, cmfg = 194 },
    Entry = { bar = "#45301c", fg = "#f6dcc4", badge = "#fe8019", on = "#1d2021", cbar = 94, cfg = 223, cb = 208, con = 234,
      mid = "#7c481b", mfg = "#fde8d4", cmid = 130, cmfg = 230 },
    Ext = { bar = "#3c3418", fg = "#f2e5bc", badge = "#fabd2f", on = "#1d2021", cbar = 58, cfg = 230, cb = 214, con = 234,
      mid = "#755d1f", mfg = "#fbf0d0", cmid = 94, cmfg = 230 },
  }
  -- a header: Badge, then chips — Mid (a shade between the badge and the bar), Dark (inverted colours on a dark
  -- background: the bar's in a light theme, the badge's in a dark one) — then the Bar to the window's edge
  local function dark(p)
    if light then return { bg = p.fg, fg = p.bar, bold = true, ctermbg = p.cfg, ctermfg = p.cbar, cterm = { bold = true } } end
    return { bg = p.on, fg = p.badge, bold = true, ctermbg = p.con, ctermfg = p.cb, cterm = { bold = true } }
  end
  for name, p in pairs(P) do
    d("Pedr" .. name .. "Bar", { bg = p.bar, fg = p.fg, ctermbg = p.cbar, ctermfg = p.cfg })
    d("Pedr" .. name .. "Badge", { bg = p.badge, fg = p.on, bold = true, ctermbg = p.cb, ctermfg = p.con, cterm = { bold = true } })
    d("Pedr" .. name .. "Dark", dark(p))
    if p.mid then
      d("Pedr" .. name .. "Mid", { bg = p.mid, fg = p.mfg, bold = true, ctermbg = p.cmid, ctermfg = p.cmfg, cterm = { bold = true } })
    end
  end
  d("PedrPrompt", dark(P.Main)) -- the prompt at PEDR's input line: one chip, PEDR's Dark
  local C = light and { orange = "#af3a03", grey = "#7c6f64", fg = "#3c3836", aqua = "#427b58", yellow = "#b57614",
    green = "#79740e", red = "#9d0006", blue = "#076678", purple = "#8f3f71", chipfg = "#fbf1c7", magenta = "#a0447a",
    cyan = "#0e6e8c" }
    or { orange = "#fe8019", grey = "#a89984", fg = "#ebdbb2", aqua = "#8ec07c", yellow = "#fabd2f", green = "#b8bb26",
      red = "#fb4934", blue = "#83a598", purple = "#d3869b", chipfg = "#1d2021", magenta = "#d386b4", cyan = "#7fd4ff" }
  d("PedrSection", { fg = C.orange, bold = true, ctermfg = 208, cterm = { bold = true } })
  -- section lines of ENTRIES in their status' colour: text only, no background
  for st, col in pairs({ BAD = { C.red, 167 }, LOST = { C.magenta, 132 }, UNDER = { C.orange, 208 },
    ["1LOC"] = { C.cyan, 31 }, MVER = { C.green, 142 }, OK = { C.green, 142 }, OLD = { C.grey, 246 } }) do
    d("PedrSec" .. st, { fg = col[1], bold = true, ctermfg = col[2], cterm = { bold = true } })
  end
  d("PedrLabel", { fg = C.grey, bold = true, ctermfg = 246, cterm = { bold = true } })
  d("PedrVal", { fg = C.fg, ctermfg = light and 237 or 223 })
  d("PedrSha", { fg = C.blue, bold = true, ctermfg = 109, cterm = { bold = true } })
  d("PedrName", { fg = C.fg, bold = true, ctermfg = light and 237 or 223, cterm = { bold = true } })
  d("PedrExt", { fg = C.aqua, bold = true, ctermfg = 108, cterm = { bold = true } })
  d("PedrBar", { fg = C.yellow, ctermfg = 214 })
  d("PedrNote", { fg = C.purple, italic = true, ctermfg = 175, cterm = { italic = true } })
  d("PedrOk", { fg = C.green, bold = true, ctermfg = 142, cterm = { bold = true } })
  d("PedrLoading", { fg = C.yellow, bold = true, ctermfg = 214, cterm = { bold = true } })
  d("PedrWarn", { fg = C.orange, bold = true, ctermfg = 208, cterm = { bold = true } })
  d("PedrBad", { fg = C.red, bold = true, ctermfg = 167, cterm = { bold = true } })
  d("PedrLost", { fg = C.magenta, bold = true, ctermfg = 132, cterm = { bold = true } })
  d("PedrLoc", { fg = C.cyan, bold = true, ctermfg = 31, cterm = { bold = true } })
  d("PedrDim", { link = "Comment" })
  d("PedrKeyChip", { bg = C.orange, fg = C.chipfg, bold = true, ctermbg = 208, ctermfg = 234, cterm = { bold = true } })
  -- edge chips: a dark background and a bright text per state (any theme); the value in the same colours inverted
  for name, c in pairs({
    Up = { "#1f3d1f", "#b8f56a", 22, 154 }, Loading = { "#3d3510", "#ffd75f", 58, 221 },
    Warn = { "#4a2a0a", "#ffaf5f", 94, 215 }, Bad = { "#4a1414", "#ff6b6b", 52, 203 },
    Old = { "#303030", "#bcbcbc", 236, 250 },
    Loc = { "#102f45", "#7fd4ff", 24, 117 }, -- 1LOC: every copy at one location
  }) do
    d("PedrEdge" .. name, { bg = c[1], fg = c[2], bold = true, ctermbg = c[3], ctermfg = c[4], cterm = { bold = true } })
    d("PedrEdge" .. name .. "Inv", { bg = c[2], fg = c[1], bold = true, ctermbg = c[4], ctermfg = c[3], cterm = { bold = true } })
  end
  -- faint marks keep their own hues, dimmer: LOST (magenta) and an offline extent (pink-grey)
  d("PedrEdgeLost", { bg = "#2b1a2b", fg = "#b48ab4", bold = true, ctermbg = 236, ctermfg = 139, cterm = { bold = true } })
  d("PedrEdgeLostInv", { bg = "#b48ab4", fg = "#2b1a2b", bold = true, ctermbg = 139, ctermfg = 236, cterm = { bold = true } })
  d("PedrEdgeOff", { bg = "#2e2a2c", fg = "#b09aa6", bold = true, ctermbg = 236, ctermfg = 145, cterm = { bold = true } })
  d("PedrEdgeOffInv", { bg = "#b09aa6", fg = "#2e2a2c", bold = true, ctermbg = 145, ctermfg = 236, cterm = { bold = true } })
  d("PedrThink", { fg = light and "#8a8a7a" or "#7c7a70", italic = true, ctermfg = 244, cterm = { italic = true } })
end
set_hl()
api.nvim_create_autocmd("ColorScheme", { callback = set_hl })

local function valid_win(w) return w and api.nvim_win_is_valid(w) end
local function valid_buf(b) return b and api.nvim_buf_is_valid(b) end
local function nn(v) return v ~= nil and v ~= vim.NIL end

api.nvim_set_decoration_provider(NS_PROMPT, {
  on_win = function(_, _, buf) return S ~= nil and S.bufs ~= nil and buf == S.bufs.chat end,
  on_line = function(_, _, buf, row)
    if row ~= api.nvim_buf_line_count(buf) - 1 then return end
    local line = api.nvim_buf_get_lines(buf, row, row + 1, false)[1] or ""
    if line:sub(1, #PROMPT) == PROMPT then
      api.nvim_buf_set_extmark(buf, NS_PROMPT, row, 0, { end_col = #PROMPT_CHIP, hl_group = "PedrPrompt", ephemeral = true, priority = 200 })
    end
  end,
})

--- the sha256 a line of pfi.yson.yaml is about: <sha256>: {"pfi": [...], ...}
local function line_sha(line)
  local h = line and line:match("^%s*(%x+)%s*:")
  return h and #h == 64 and h:lower() or nil
end

-- PFI is the file itself (thousands of lines, edited by hand): its chips are drawn for the visible lines only, from
-- the sha256 each line starts with, so they follow the lines as you edit
api.nvim_set_decoration_provider(NS_PFI, {
  on_win = function(_, _, buf) return S ~= nil and S.marks ~= nil and S.pfi_buf ~= nil and buf == S.pfi_buf end,
  on_line = function(_, _, buf, row)
    local sha = line_sha(api.nvim_buf_get_lines(buf, row, row + 1, false)[1])
    local m = sha and S.marks[sha]
    if not m then return end
    local edge = "PedrEdge" .. (EDGE[m[1]] or "Old")
    local label = nn(m[3]) and m[3] == "1disk" and "1DISK" or tostring(m[1])
    api.nvim_buf_set_extmark(buf, NS_PFI, row, 0, { virt_text = { { " " .. label .. " ", edge }, { " " .. tostring(m[2]) .. " ", edge .. "Inv" } },
      virt_text_pos = "right_align", ephemeral = true, priority = 80 })
  end,
})

local function notify(msg, level) vim.notify("pedr: " .. msg, level or vim.log.levels.INFO) end
local LOAD_CWD = fn.getcwd()
local function send(msg)
  if S and S.job then fn.chansend(S.job, vim.json.encode(msg) .. "\n") end
end
local function esc(s) return (tostring(s or ""):gsub("%%", "%%%%")) end
local function in_tab() return S ~= nil and S.tab ~= nil and api.nvim_tabpage_is_valid(S.tab) and api.nvim_get_current_tabpage() == S.tab end
local function win_in_tab(w) return valid_win(w) and S.tab ~= nil and api.nvim_win_get_tabpage(w) == S.tab end

-- ---------------------------------------------------------------- pane text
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
  local at
  if key == "chat" then
    at = api.nvim_buf_line_count(buf) - 1
  else
    at = api.nvim_buf_line_count(buf)
    if at == 1 and api.nvim_buf_get_lines(buf, 0, 1, false)[1] == "" then at = 0 end
  end
  vim.bo[buf].modifiable = true
  if key == "chat" then
    api.nvim_buf_set_lines(buf, at, at, false, lines)
  else
    api.nvim_buf_set_lines(buf, at, at == 0 and 1 or at, false, lines)
  end
  if key ~= "chat" then vim.bo[buf].modifiable = false end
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

-- PEDR's and LLM's headers as chips: {text, "Mid" | "Dark" | "Bar", shrinks}; the Bar runs on to the window's edge
local function main_chips()
  local st = S and S.state or {}
  local rest = {}
  local job = nn(st.job) and st.job or nil
  if job and nn(job.text) and job.text ~= "" then rest[#rest + 1] = job.text end
  if (st.queue or 0) > 0 then rest[#rest + 1] = st.queue .. " queued" end
  if st.auto then rest[#rest + 1] = "AUTO" end
  if not joined() then rest[#rest + 1] = "🌐 off" end
  if nn(st.approval) then rest[#rest + 1] = "❓ y/n/a" end
  local mid
  if job then
    mid = "● " .. tostring(job.what) .. (nn(job.pct) and (" " .. tostring(job.pct) .. "%") or "")
  elseif st.busy then
    mid = "● " .. tostring(st.phase or "busy")
  else
    mid = S and S.job and "○ idle" or "✖ stopped"
  end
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
  return "%#Pedr" .. color .. "Badge# " .. esc(badge) .. " %#Pedr" .. color .. "Bar# " .. esc(fit(text, math.max(1, room)))
end

--- A header of chips after the badge (see main_chips); the part that shrinks takes what the others leave.
--- A part {label, stat = "PedrEdgeUp", value = 10} is an edge chip pair: the label in the state's colours, the value
--- in the same colours inverted; the pairs follow each other with no gap.
local function chips(color, badge, parts, w)
  local head = " " .. badge .. " "
  local fixed = fn.strdisplaywidth(head)
  for _, p in ipairs(parts) do
    if p.stat then
      fixed = fixed + fn.strdisplaywidth(" " .. p[1] .. "  " .. tostring(p.value) .. " ")
    elseif p[1] ~= "" and not p[3] then
      fixed = fixed + fn.strdisplaywidth(" " .. p[1] .. " ")
    end
  end
  local out, last = { "%#Pedr" .. color .. "Badge#" .. esc(head) }, "Badge"
  for _, p in ipairs(parts) do
    if p.stat then
      out[#out + 1] = "%#" .. p.stat .. "# " .. esc(p[1]) .. " %#" .. p.stat .. "Inv# " .. esc(tostring(p.value)) .. " "
      last = "stat"
    elseif p[1] ~= "" then
      local text = p[3] and fit(p[1], math.max(1, api.nvim_win_get_width(w) - fixed - 2)) or p[1]
      out[#out + 1] = "%#Pedr" .. color .. p[2] .. "# " .. esc(text) .. " "
      last = p[2]
    end
  end
  if last ~= "Bar" then out[#out + 1] = "%#Pedr" .. color .. "Bar#" end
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
  local w = S.wins.pfi
  if valid_win(w) then
    -- PFI · the file [+] · ]] target (the filter) · the entries pedr knows
    local b = api.nvim_win_get_buf(w)
    local mod = valid_buf(b) and vim.bo[b].modified
    local f = nn(st.filter) and st.filter ~= "" and ("  ]] “" .. st.filter .. "”") or ""
    -- then the entries per status, as their edge chips (label, the count inverted): 1DISK 3 · OK 10 …
    local parts = { { fn.fnamemodify(S.pfi_path, ":t") .. (mod and " [+]" or "") .. f, "Mid", true } }
    for _, x in ipairs(S.stats or {}) do
      parts[#parts + 1] = { tostring(x[1]), stat = "PedrEdge" .. (EDGE[x[2]] or "Old"), value = tostring(x[3]) }
    end
    parts[#parts + 1] = { tostring(S.total or 0), "Dark" }
    vim.wo[w].winbar = chips("Pfi", "PFI", parts, w)
  end
  w = S.wins.entry
  if valid_win(w) then
    local e = S.entry or {}
    vim.wo[w].winbar = chips("Entry", "ENTRY", {
      { nn(e.title) and tostring(e.title) or "", "Mid", true },
      { nn(e.chip) and e.chip ~= "" and tostring(e.chip) or "", "Dark" },
    }, w)
  end
  w = S.wins.ext
  if valid_win(w) then
    vim.wo[w].winbar = chips("Ext", "EXTENTS", {
      { tostring(st.home or ""), "Mid", true },
      { "🔌" .. tostring(S.mounted or 0), "Dark" },
    }, w)
  end
end

-- ---------------------------------------------------------------- layout
local function pane_opts(w, wrap)
  vim.wo[w].wrap = wrap
  vim.wo[w].number, vim.wo[w].relativenumber, vim.wo[w].list = false, false, false
  vim.wo[w].signcolumn, vim.wo[w].foldcolumn = "no", "0"
  vim.wo[w].cursorline = false
end

local function frac(v, default, whole)
  local x = tonumber(v) or default
  return x < 1 and math.floor(whole * x) or math.floor(x)
end

local function sizes()
  if not (S and in_tab()) then return end
  local avail = vim.o.lines - vim.o.cmdheight - 1
  local h = math.max(6, math.min(frac(vim.g.pedr_bottom_height, 0.3, avail), avail - 10))
  local cols = vim.o.columns
  for _, key in ipairs(BOTTOM) do
    local w = S.wins[key]
    if valid_win(w) then pcall(api.nvim_win_set_height, w, h); vim.wo[w].winfixheight = true end
  end
  if valid_win(S.wins.log) then pcall(api.nvim_win_set_width, S.wins.log, frac(vim.g.pedr_llm_width, 0.34, cols)) end
  if valid_win(S.wins.iface) then pcall(api.nvim_win_set_width, S.wins.iface, frac(vim.g.pedr_iface_width, 0.26, cols)) end
  if valid_win(S.wins.pfi) then pcall(api.nvim_win_set_width, S.wins.pfi, frac(vim.g.pedr_pfi_width, 0.5, cols)) end
  local top = avail - h - 1
  if valid_win(S.wins.ext) then
    local n = valid_buf(S.bufs.ext) and api.nvim_buf_line_count(S.bufs.ext) or 6
    local want = vim.g.pedr_ext_height and frac(vim.g.pedr_ext_height, 0.45, top) or math.min(n, math.floor(top * 0.45))
    vim.wo[S.wins.ext].winfixheight = false
    pcall(api.nvim_win_set_height, S.wins.ext, math.max(3, want))
    vim.wo[S.wins.ext].winfixheight = true
  end
end

local function layout()
  if not S then return end
  if not (S.tab and api.nvim_tabpage_is_valid(S.tab)) then
    vim.cmd("tabnew")
    S.tab = api.nvim_get_current_tabpage()
    local scratch = api.nvim_get_current_buf()
    local w = api.nvim_get_current_win()
    api.nvim_win_set_buf(w, M.pfi_buf())
    if api.nvim_buf_get_name(scratch) == "" and scratch ~= S.pfi_buf then pcall(api.nvim_buf_delete, scratch, { force = true }) end
    S.wins = { pfi = w }
  end
  if not in_tab() then return end
  local W = S.wins
  for _, key in ipairs({ "pfi", "entry", "ext", "chat", "log", "iface" }) do
    if W[key] and not win_in_tab(W[key]) then W[key] = nil end
  end
  if not W.pfi then
    W.pfi = api.nvim_open_win(M.pfi_buf(), false, valid_win(W.entry) and { split = "left", win = W.entry } or { split = "above", win = -1 })
  end
  if not W.chat then
    W.chat = api.nvim_open_win(S.bufs.chat, false, { split = "below", win = -1 })
    pcall(api.nvim_win_set_cursor, W.chat, { api.nvim_buf_line_count(S.bufs.chat), 0 })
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
  if not W.entry then W.entry = api.nvim_open_win(S.bufs.entry, false, { split = "right", win = W.pfi }) end
  if not W.ext then W.ext = api.nvim_open_win(S.bufs.ext, false, { split = "below", win = W.entry }) end
  for _, key in ipairs(BOTTOM) do
    local w = W[key]
    if valid_win(w) then
      pane_opts(w, true)
      vim.wo[w].winhighlight = ("WinBar:Pedr%s,WinBarNC:Pedr%s"):gsub("%%s", COLOR[key] .. "Bar")
    end
  end
  -- PFI: the file itself, with line numbers
  local pw = W.pfi
  vim.wo[pw].number, vim.wo[pw].relativenumber = true, false
  vim.wo[pw].cursorline, vim.wo[pw].wrap, vim.wo[pw].signcolumn, vim.wo[pw].foldcolumn = true, false, "no", "0"
  vim.wo[pw].winhighlight = "WinBar:PedrPfiBar,WinBarNC:PedrPfiBar"
  pane_opts(W.entry, false)
  vim.wo[W.entry].cursorline = true
  vim.wo[W.entry].winhighlight = "WinBar:PedrEntryBar,WinBarNC:PedrEntryBar"
  pane_opts(W.ext, false)
  vim.wo[W.ext].cursorline = true
  vim.wo[W.ext].winhighlight = "WinBar:PedrExtBar,WinBarNC:PedrExtBar"
  sizes()
  refresh_bars()
end

local function refresh()
  if not S then return end
  if in_tab() then layout() else refresh_bars() end
end

-- ---------------------------------------------------------------- the three views
local function set_doc(buf, ns, lines, hls)
  vim.bo[buf].modifiable = true
  api.nvim_buf_set_lines(buf, 0, -1, false, lines or {})
  vim.bo[buf].modifiable = false
  api.nvim_buf_clear_namespace(buf, ns, 0, -1)
  for _, h in ipairs(hls or {}) do
    pcall(api.nvim_buf_set_extmark, buf, ns, h[1], h[2], { end_col = h[3], hl_group = h[4], priority = 70 })
  end
end

--- the sha256 under the cursor: in the current window when it shows pfi.yson.yaml, else in PFI's window
local function cur_sha()
  if not S then return nil end
  local w = api.nvim_get_current_win()
  if not (S.pfi_buf and api.nvim_win_get_buf(w) == S.pfi_buf) then w = S.wins.pfi end
  if not valid_win(w) then return nil end
  local row = api.nvim_win_get_cursor(w)[1]
  return line_sha(api.nvim_buf_get_lines(api.nvim_win_get_buf(w), row - 1, row, false)[1])
end

local function redraw_pfi()
  if not (S and valid_buf(S.pfi_buf)) then return end
  if not pcall(api.nvim__redraw, { buf = S.pfi_buf, valid = false }) then vim.cmd("redraw!") end
end

local function on_marks(msg)
  S.marks, S.total, S.stats = msg.marks or {}, msg.total or 0, msg.stats or {}
  redraw_pfi()
  if not S.sel and valid_buf(S.pfi_buf) then -- ENTRY shows the entry of the cursor line, else the first one
    local sha = cur_sha()
    if not sha then
      for _, l in ipairs(api.nvim_buf_get_lines(S.pfi_buf, 0, math.min(200, api.nvim_buf_line_count(S.pfi_buf)), false)) do
        sha = line_sha(l)
        if sha then break end
      end
    end
    if sha then S.sel = sha; send({ t = "op", op = "select", sha = sha }) end
  end
  refresh_bars()
end

--- ]] / [[ in PFI: the next / previous line whose entry matches the filter, or is at risk when there is none
function M.jump(dir, from_top)
  local w = S and S.wins.pfi
  if not valid_win(w) then return end
  local b = api.nvim_win_get_buf(w)
  local lines = api.nvim_buf_get_lines(b, 0, -1, false)
  local n = #lines
  local row = from_top and (dir > 0 and 0 or 1) or api.nvim_win_get_cursor(w)[1]
  for k = 1, n do
    local i = (row - 1 + dir * k) % n + 1
    local sha = line_sha(lines[i])
    local m = sha and S.marks and S.marks[sha]
    if sha and ((S.filter_set and S.filter_set[sha]) or (not S.filter_set and m and RISK[m[1]])) then
      api.nvim_win_set_cursor(w, { i, 0 })
      return
    end
  end
  notify(S.filter_set and "no line matches the filter" or "no entry at risk in the file")
end

local function on_filter(msg)
  if nn(msg.shas) then
    S.filter_set = {}
    for _, h in ipairs(msg.shas) do S.filter_set[h] = true end
  else
    S.filter_set = nil
  end
  refresh_bars()
  if in_tab() then M.jump(1, true) end
end

--- pedr wrote pfi.yson.yaml: its buffer reloads (unless you have unsaved edits — then pedr waits for your :w)
local function on_pfi_written()
  local b = S.pfi_buf
  if not (valid_buf(b) and api.nvim_buf_is_loaded(b)) then return end
  if vim.bo[b].modified then
    return notify("pfi.yson.yaml changed on disk; your buffer has unsaved edits (:e! takes pedr's)", vim.log.levels.WARN)
  end
  pcall(api.nvim_buf_call, b, function() vim.cmd("silent! checktime") end)
  redraw_pfi()
end

local function on_entry(msg)
  S.entry = msg
  set_doc(S.bufs.entry, NS_ENTRY, msg.lines, msg.hls)
  refresh_bars()
end

local function on_exts(msg)
  S.ext_rows, S.mounted = msg.rows or {}, msg.mounted or 0
  local b = S.bufs.ext
  local n_before = api.nvim_buf_line_count(b)
  set_doc(b, NS_EXT, msg.lines, msg.hls)
  for k, r in pairs(S.ext_rows) do
    local row = tonumber(k)
    if row and nn(r.chips) and #r.chips > 0 then
      local vt = {}
      for _, c in ipairs(r.chips) do vt[#vt + 1] = { c[1], c[2] } end
      pcall(api.nvim_buf_set_extmark, b, NS_EXT, row, 0, { virt_text = vt, virt_text_pos = "right_align", priority = 80 })
    end
  end
  if api.nvim_buf_line_count(b) ~= n_before then sizes() end
  refresh_bars()
end

local function ext_label()
  if not (S and valid_win(S.wins.ext)) then return nil end
  local row = api.nvim_win_get_cursor(S.wins.ext)[1] - 1
  for r = row, math.max(0, row - 3), -1 do -- a ⚠ line under an extent belongs to it
    local x = S.ext_rows and S.ext_rows[tostring(r)]
    if x then return x.label end
  end
  return nil
end

-- ---------------------------------------------------------------- navigation
function M.focus(key)
  if not (S and S.wins) then return end
  local w = S.wins[key]
  if not valid_win(w) then w, key = S.wins.chat, "chat" end
  if not valid_win(w) then return end
  api.nvim_set_current_win(w)
  if key == "chat" then
    pcall(api.nvim_win_set_cursor, w, { api.nvim_buf_line_count(S.bufs.chat), 0 })
    vim.cmd("startinsert!")
  else
    vim.cmd("stopinsert")
  end
end

local ORDER = { "pfi", "entry", "ext", "chat", "log", "iface" }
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
  M.focus("pfi")
end

function M.back()
  if S and S.prev_tab and api.nvim_tabpage_is_valid(S.prev_tab) and S.prev_tab ~= S.tab then
    vim.cmd("stopinsert")
    api.nvim_set_current_tabpage(S.prev_tab)
    if valid_win(S.anchor) and api.nvim_win_get_tabpage(S.anchor) == S.prev_tab then pcall(api.nvim_set_current_win, S.anchor) end
  end
end

function M.toggle()
  if not S then return M.start() end
  if in_tab() then return M.back() end
  M.show()
end

-- ---------------------------------------------------------------- selection (PFI -> ENTRY)
local select_timer
local function select_soon()
  if select_timer then select_timer:stop() end
  select_timer = vim.defer_fn(function()
    select_timer = nil
    local sha = cur_sha()
    if sha and sha ~= S.sel then
      S.sel = sha
      send({ t = "op", op = "select", sha = sha })
    end
  end, 120)
end

-- ---------------------------------------------------------------- backend messages
local function on_message(msg)
  if msg.t == "w" then
    local b = (msg.b == "iface" or msg.b == "log") and msg.b or "chat"
    if msg.raw then
      append_raw(b, msg.text, nn(msg.hl) and msg.hl or nil)
    else
      if msg.eos then S.raw_row = nil end
      if not msg.eos or (msg.text or "") ~= "" then append(b, msg.text, nn(msg.hl) and msg.hl or nil) end
    end
  elseif msg.t == "state" then
    local was = joined()
    S.state = msg
    if joined() ~= was then refresh() else refresh_bars() end
  elseif msg.t == "marks" then
    on_marks(msg)
  elseif msg.t == "filter" then
    on_filter(msg)
  elseif msg.t == "pfi_written" then
    on_pfi_written()
  elseif msg.t == "entry" then
    on_entry(msg)
  elseif msg.t == "exts" then
    on_exts(msg)
  elseif msg.t == "show" then
    M.show()
    M.focus("chat")
  elseif msg.t == "alert" then
    if not in_tab() then notify(msg.text or "", vim.log.levels.WARN) end
  elseif msg.t == "exit" then
    append("chat", "backend exited", "Comment")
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
  append("chat", "pedr stopped (exit " .. tostring(code) .. "). :Pedr restarts it.", code == 0 and "Comment" or "ErrorMsg")
  S.state = {}
  refresh()
end

-- ---------------------------------------------------------------- input and keys
local function submit(text)
  text = vim.trim(text or "")
  if text == "" then return end
  if not (S and S.job) then return notify("not running (:Pedr)", vim.log.levels.WARN) end
  send({ t = "input", text = text })
end

local function common_keys(b)
  local o = { buffer = b, silent = true, nowait = true }
  vim.keymap.set("n", "<Tab>", function() cycle(1) end, o)
  vim.keymap.set("n", "<S-Tab>", function() cycle(-1) end, o)
  vim.keymap.set("n", "q", function() M.back() end, o)
  vim.keymap.set("n", "<C-c>", function() send({ t = "cancel" }) end, o)
  vim.keymap.set("n", "i", function() M.focus("chat") end, o)
end

--- the entry the keys act on: the one ENTRY shows
local function the_sha()
  local sha = S.entry and nn(S.entry.sha) and S.entry.sha or nil
  if not sha then notify("no entry under the cursor", vim.log.levels.WARN) end
  return sha
end

local function entry_loc()
  if not (S and S.entry and valid_win(S.wins.entry)) then return nil end
  local row = api.nvim_win_get_cursor(S.wins.entry)[1] - 1
  local locs = S.entry.locs
  return type(locs) == "table" and locs[tostring(row)] or nil
end

local function mounted_labels()
  local out = {}
  for _, r in pairs(S.ext_rows or {}) do
    if nn(r.chips) and r.chips[1] and vim.trim(r.chips[1][1]) == "ON" then out[#out + 1] = r.label end
  end
  table.sort(out)
  return out
end

local function entry_keys(b)
  local o = { buffer = b, silent = true, nowait = true }
  local function op(name, extra)
    local sha = the_sha()
    if sha then send(vim.tbl_extend("force", { t = "op", op = name, sha = sha }, extra or {})) end
  end
  vim.keymap.set("n", "v", function()
    local loc = entry_loc()
    if loc then return send({ t = "op", op = "verify", loc = loc }) end
    op("verify")
  end, o)
  vim.keymap.set("n", "c", function() op("replicate") end, o)
  vim.keymap.set("n", "C", function()
    local sha = the_sha()
    if not sha then return end
    vim.ui.select(mounted_labels(), { prompt = "pedr: copy " .. sha:sub(1, 10) .. " to" }, function(choice)
      if choice then send({ t = "op", op = "replicate", sha = sha, to = choice }) end
    end)
  end, o)
  vim.keymap.set("n", "R", function() op("repair") end, o)
  vim.keymap.set("n", "o", function() op("fetch") end, o)
  vim.keymap.set("n", "y", function()
    local sha = the_sha()
    if sha then fn.setreg('"', sha); fn.setreg("+", sha); notify("yanked " .. sha) end
  end, o)
  vim.keymap.set("n", "m", function() -- m: a memo (n stays the search's next)
    local sha = the_sha()
    if not sha then return end
    vim.ui.input({ prompt = "pedr: note on " .. sha:sub(1, 10) .. ": " }, function(v)
      if v and vim.trim(v) ~= "" then send({ t = "op", op = "note", sha = sha, text = vim.trim(v) }) end
    end)
  end, o)
  vim.keymap.set("n", "#", function()
    local sha = the_sha()
    if not sha then return end
    vim.ui.input({ prompt = "pedr: copies wanted for " .. sha:sub(1, 10) .. " (0 = the default): " }, function(v)
      if v and v:match("^%s*%d+%s*$") then send({ t = "op", op = "want", sha = sha, n = tonumber(v) }) end
    end)
  end, o)
  vim.keymap.set("n", "a", function()
    local sha = the_sha()
    M.focus("chat")
    if sha then vim.schedule(function() api.nvim_feedkeys(sha:sub(1, 10) .. " ", "n", false) end) end
  end, o)
  vim.keymap.set("n", "r", function() send({ t = "op", op = "refresh" }) end, o)
  vim.keymap.set("n", "<CR>", function() -- a line of VERSIONS: go to that version
    local row = api.nvim_win_get_cursor(0)[1] - 1
    local h = S.entry and type(S.entry.shas) == "table" and S.entry.shas[tostring(row)] or nil
    if not h or h == S.entry.sha then return end
    S.sel = h
    send({ t = "op", op = "select", sha = h })
    local w = S.wins.pfi
    if valid_win(w) then
      for i, l in ipairs(api.nvim_buf_get_lines(api.nvim_win_get_buf(w), 0, -1, false)) do
        if line_sha(l) == h then pcall(api.nvim_win_set_cursor, w, { i, 0 }); break end
      end
    end
  end, o)
  do
    vim.keymap.set("n", "x", function()
      local loc = entry_loc()
      if not loc then return notify("put the cursor on a replica line", vim.log.levels.WARN) end
      if fn.confirm("pedr: forget " .. loc .. " in the catalog? (the file stays where it is)", "&yes\n&no", 2) == 1 then
        send({ t = "op", op = "forget", loc = loc })
      end
    end, o)
  end
end

function M.filter(text)
  if text then return send({ t = "op", op = "filter", text = text }) end
  local cur = S.state and nn(S.state.filter) and S.state.filter or ""
  vim.ui.input({ prompt = "pedr: ]] / [[ go to (words, bad lost under 1disk 1loc mver ok old, DATUM_XXXX; empty = at risk): ", default = cur },
    function(v) if v ~= nil then send({ t = "op", op = "filter", text = vim.trim(v) }) end end)
end

--- pfi.yson.yaml is your file: <CR>, <Tab>/<S-Tab>, ]] and [[ act only in pedr's PFI window (elsewhere: Vim's own)
function M._pfi_keys(b)
  local function in_pfi() return S and in_tab() and api.nvim_get_current_win() == S.wins.pfi end
  local o = { buffer = b, silent = true, expr = true }
  local function key(lhs, f)
    vim.keymap.set("n", lhs, function() if in_pfi() then vim.schedule(f); return "" end return lhs end, o)
  end
  key("<CR>", function() M.focus("entry") end)
  key("<Tab>", function() cycle(1) end)
  key("<S-Tab>", function() cycle(-1) end)
  key("]]", function() M.jump(1) end)
  key("[[", function() M.jump(-1) end)
  api.nvim_create_autocmd("BufWritePre", { group = api.nvim_create_augroup("pedr_pfi_lf", { clear = true }), buffer = b,
    callback = function() vim.bo[b].fileformat = "unix" end })
end

local function pfi_path()
  local p = vim.g.pedr_pfi
  if not p or p == "" then
    p = (vim.g.pedr_home or vim.env.PEDRIVE_HOME or "~/echo-home/agilite/pedrive") .. "/pfi.yson.yaml"
  end
  return native(fn.fnamemodify(fn.expand(p), ":p"))
end

local function is_pfi(buf)
  return S ~= nil and S.pfi_path ~= nil and valid_buf(buf) and fn.fnamemodify(api.nvim_buf_get_name(buf), ":p") == S.pfi_path
end

function M.pfi_buf()
  if valid_buf(S.pfi_buf) and is_pfi(S.pfi_buf) then return S.pfi_buf end
  local b = fn.bufadd(S.pfi_path)
  fn.bufload(b)
  vim.bo[b].buflisted = true
  if vim.bo[b].filetype == "" then vim.bo[b].filetype = "yaml" end
  vim.bo[b].autoread = true
  S.pfi_buf = b
  M._pfi_keys(b)
  return b
end

local function ext_keys(b)
  common_keys(b)
  local o = { buffer = b, silent = true, nowait = true }
  local function with(f)
    return function()
      local l = ext_label()
      if not l then return notify("put the cursor on an extent", vim.log.levels.WARN) end
      f(l)
    end
  end
  vim.keymap.set("n", "s", with(function(l) send({ t = "op", op = "scan", label = l }) end), o)
  vim.keymap.set("n", "v", with(function(l) send({ t = "op", op = "pending", label = l }) end), o)
  vim.keymap.set("n", "S", with(function(l) send({ t = "op", op = "scrub", label = l }) end), o)
  vim.keymap.set("n", "a", with(function(l)
    if fn.confirm("pedr: give " .. l .. " an id (written into its .pedrive and extents.yaml)?", "&yes\n&no", 2) == 1 then
      send({ t = "op", op = "adopt", label = l })
    end
  end), o)
  for key, what in pairs({ d = "device", L = "location" }) do
    vim.keymap.set("n", key, with(function(l)
      vim.ui.input({ prompt = "pedr: " .. what .. " of " .. l .. " (empty clears): " }, function(v)
        if v ~= nil then send({ t = "op", op = what, label = l, text = vim.trim(v) }) end
      end)
    end), o)
  end
  vim.keymap.set("n", "+", with(function(l)
    if fn.confirm("pedr: add " .. l .. " to extents.yaml (your inventory of drives)?", "&yes\n&no", 2) == 1 then
      send({ t = "op", op = "enroll", label = l })
    end
  end), o)
  vim.keymap.set("n", "<CR>", with(function(l) M.focus("pfi"); send({ t = "op", op = "filter", text = l }) end), o)
  vim.keymap.set("n", "r", function() send({ t = "op", op = "refresh" }) end, o)
end

local function create_buffers()
  local chat = api.nvim_create_buf(false, true)
  vim.bo[chat].buftype = "prompt"
  vim.bo[chat].bufhidden = "hide"
  vim.bo[chat].filetype = "pedrchat"
  pcall(api.nvim_buf_set_name, chat, "pedr://chat")
  fn.prompt_setprompt(chat, PROMPT)
  fn.prompt_setcallback(chat, function(text)
    vim.schedule(function()
      local n = api.nvim_buf_line_count(chat)
      for i = n - 1, math.max(1, n - 40), -1 do
        if api.nvim_buf_get_lines(chat, i - 1, i, false)[1] == PROMPT .. text then
          api.nvim_buf_set_lines(chat, i - 1, i, false, {})
          break
        end
      end
    end)
    submit(text)
  end)
  fn.prompt_setinterrupt(chat, function() send({ t = "cancel" }) end)
  local bufs = { chat = chat }
  for key, ft in pairs({ log = "pedrlog", iface = "pedriface", entry = "pedrentry", ext = "pedrextents" }) do
    local b = api.nvim_create_buf(false, true)
    vim.bo[b].bufhidden = "hide"
    vim.bo[b].filetype = ft
    vim.bo[b].modifiable = false
    pcall(api.nvim_buf_set_name, b, "pedr://" .. (({ log = "llm", ext = "extents" })[key] or key))
    bufs[key] = b
  end
  common_keys(bufs.log)
  common_keys(bufs.iface)
  common_keys(bufs.entry)
  entry_keys(bufs.entry)
  ext_keys(bufs.ext)
  for key, text in pairs({ entry = " ENTRY — move the cursor to an entry in PFI",
    ext = " EXTENTS — waiting for pedr…" }) do
    vim.bo[bufs[key]].modifiable = true
    api.nvim_buf_set_lines(bufs[key], 0, -1, false, { text })
    vim.bo[bufs[key]].modifiable = false
  end
  local o = { buffer = chat, silent = true, nowait = true }
  vim.keymap.set("n", "<Tab>", function() cycle(1) end, o)
  vim.keymap.set("n", "<S-Tab>", function() cycle(-1) end, o)
  vim.keymap.set("n", "q", function() M.back() end, o)
  vim.keymap.set("n", "<C-c>", function() send({ t = "cancel" }) end, o)
  vim.keymap.set("n", "i", function() M.focus("chat") end, o)
  return bufs
end

-- ---------------------------------------------------------------- lifecycle
local function normalize_args(args)
  args = args or vim.g.pedr_args or {}
  if type(args) == "string" then args = vim.split(args, "%s+", { trimempty = true }) end
  local out = {}
  for _, a in ipairs(args) do out[#out + 1] = tostring(a) end
  -- "--port gml8" (or gml8:<name>): the LLM service gml8 provides, found on its bus; none up: g:LMSH_PORT, else 8080
  local ok, bus = pcall(function()
    return package.loaded.gml8bus or dofile(fn.fnamemodify(SCRIPT_DIR, ":h") .. "/gmlama/gml8bus.lua")
  end)
  if ok and type(bus) == "table" and bus.resolve_args then out = bus.resolve_args(out, { by = "pedr" }) end
  return out
end

function M.start(args, opts)
  opts = opts or {}
  if S and S.job then
    if opts.show ~= false then M.toggle() end
    return
  end
  args = normalize_args(args)
  local py = vim.g.pedr_python or (fn.has("win32") == 1 and fn.executable("python") == 1 and "python" or "python3")
  local pfi = pfi_path()
  local cmd = { py, "-u", SCRIPT_DIR .. "/pedr.py", "--pfi", pfi }
  if vim.g.pedr_home then vim.list_extend(cmd, { "--home", native(fn.fnamemodify(fn.expand(vim.g.pedr_home), ":p")) }) end
  if vim.g.pedr_memory then vim.list_extend(cmd, { "--memory", native(fn.fnamemodify(fn.expand(vim.g.pedr_memory), ":p")) }) end
  vim.list_extend(cmd, args)
  local old = S
  S = { bufs = old and old.bufs or create_buffers(), wins = old and old.wins or {}, tab = old and old.tab, state = {},
    marks = {}, ext_rows = {}, total = 0, mounted = 0, pfi_path = pfi, pfi_buf = old and old.pfi_buf,
    prev_tab = old and old.prev_tab or api.nvim_get_current_tabpage(), anchor = old and old.anchor or api.nvim_get_current_win() }
  if not in_tab() then S.prev_tab, S.anchor = api.nvim_get_current_tabpage(), api.nvim_get_current_win() end
  local inet_dir = native(vim.g.inet_dir and fn.expand(vim.g.inet_dir) or (fn.fnamemodify(SCRIPT_DIR, ":h") .. "/inet"))
  S.job = fn.jobstart(cmd, { cwd = LOAD_CWD, env = { INET_DIR = inet_dir, PYTHONIOENCODING = "utf-8" },
    on_stdout = on_stdout, on_stderr = on_stderr, on_exit = on_exit })
  if S.job <= 0 then
    S.job = nil
    return notify("cannot start " .. table.concat(cmd, " "), vim.log.levels.ERROR)
  end
  if opts.show ~= false then M.show() end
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
    vim.defer_fn(function() pcall(fn.jobstop, job) end, 1500)
  end
  if S.tab and api.nvim_tabpage_is_valid(S.tab) and #api.nvim_list_tabpages() > 1 then
    M.back()
    pcall(function() vim.cmd("tabclose " .. api.nvim_tabpage_get_number(S.tab)) end)
  end
  for _, b in pairs(S.bufs) do
    if valid_buf(b) then pcall(api.nvim_buf_delete, b, { force = true }) end
  end
  S = nil
end

function M.status() return S and S.job and S.state.net or nil end
function M.running() return S ~= nil and S.job ~= nil end
M._session = function() return S end

local cmd = api.nvim_create_user_command
cmd("Pedr", function(o)
  if #o.fargs > 0 and not (S and S.job) then return M.start(o.fargs) end
  M.toggle()
end, { nargs = "*", desc = "Start pedr / go to its tab / back" })
cmd("PedrToggle", function() M.toggle() end, { desc = "Go to the pedr tab / back" })
cmd("PedrAsk", function(o) M.ask(o.args) end, { nargs = "+", desc = "Ask pedr" })
cmd("PedrFilter", function(o) if ensure_started() then M.filter(o.args) end end, { nargs = "*", desc = "Filter ENTRIES" })
cmd("PedrScan", function(o) if ensure_started() then send({ t = "op", op = "scan", label = o.args ~= "" and o.args:upper() or nil }) end end,
  { nargs = "?", desc = "Scan an extent (all mounted without one)" })
cmd("PedrPlan", function() if ensure_started() then send({ t = "op", op = "plan" }) end end, { desc = "What to do, what to plug in" })
cmd("PedrSync", function() if ensure_started() then send({ t = "op", op = "sync" }) end end,
  { desc = "Store the volume's new and changed folders on extents" })
cmd("PedrCancel", function() send({ t = "cancel" }) end, {})
cmd("PedrQuit", M.quit, { desc = "Stop pedr" })

if vim.g.pedr_toggle_key then
  vim.keymap.set({ "n", "i", "t" }, vim.g.pedr_toggle_key, function()
    if fn.mode() == "t" or fn.mode() == "i" then vim.cmd("stopinsert") end
    M.toggle()
  end, { silent = true, desc = "pedr tab: go / back" })
end

local aug = api.nvim_create_augroup("pedr", { clear = true })
api.nvim_create_autocmd("VimResized", { group = aug, callback = function() if in_tab() then sizes() end end })
api.nvim_create_autocmd("TabEnter", { group = aug, callback = function() if in_tab() then layout() end end })
api.nvim_create_autocmd("TabClosed", { group = aug, callback = function()
  if S and S.tab and not api.nvim_tabpage_is_valid(S.tab) then S.tab, S.wins = nil, {} end
end })
api.nvim_create_autocmd("VimLeavePre", { group = aug, callback = function() if S and S.job then send({ t = "quit" }) end end })
api.nvim_create_autocmd("WinEnter", { group = aug, callback = function()
  if S and in_tab() and api.nvim_get_current_win() ~= S.wins.chat and fn.mode() == "i" then vim.cmd("stopinsert") end
end })
-- the PFI buffer: the cursor picks the entry; unsaved edits hold pedr's writes; a save is read back
api.nvim_create_autocmd({ "CursorMoved", "BufEnter" }, { group = aug, callback = function(ev)
  if S and S.job and is_pfi(ev.buf) then select_soon() end
end })
api.nvim_create_autocmd("BufModifiedSet", { group = aug, callback = function(ev)
  if S and S.job and is_pfi(ev.buf) then
    send({ t = "op", op = "pfi_buf", modified = vim.bo[ev.buf].modified })
    refresh_bars()
  end
end })
api.nvim_create_autocmd("BufWritePost", { group = aug, callback = function(ev)
  if S and S.job and is_pfi(ev.buf) then send({ t = "op", op = "pfi_saved" }) end
end })
api.nvim_create_autocmd("WinClosed", { group = aug, callback = function(ev)
  if not S then return end
  local w = tonumber(ev.match)
  for key, x in pairs(S.wins) do if x == w then S.wins[key] = nil end end
end })

package.loaded.pedr = M

-- ---------------------------------------------------------------- Intelligence Network
do
  local dir = vim.g.inet_dir and fn.expand(vim.g.inet_dir) or (fn.fnamemodify(SCRIPT_DIR, ":h") .. "/inet")
  local ok, inet = pcall(function() return package.loaded.inet or dofile(dir .. "/inet.lua") end)
  if ok and type(inet) == "table" then
    inet.register_agent("pedr", {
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

-- `:source pedr.lua` (pedr1) starts pedr and opens its tab, unless g:pedr_no_autostart is set.
if MODNAME == nil and not vim.g.pedr_no_autostart then M.start() end

return M
