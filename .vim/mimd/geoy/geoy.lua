-- geoy.lua: Neovim TUI of geoy, the agent that lives on this computer (requires Neovim >= 0.10).
-- Loaded through ~/echo-home/.vim/mimd/vimpage_geoy (geoy1 · geoyk).
--
-- geoy is a daemon (geoyd.py, same folder): it lives without this TUI. The tab ATTACHES to its socket
-- (<memory>/run/geoyd.sock), starting geoyd first when it is not alive; closing the tab (geoyq) only detaches —
-- geoy keeps living. Everything geoy does is shown: what it senses, where it is in its life graph, the node it works
-- in, its actions and its LLM.
--
--     ┌─ LIFE #12 review pedr … ── MG up ─ 🌱 14 ┬─ NODE #12 review pedr … ───── WORKING 2/5 ─┐
--     │ ---- HERE ----  ● #12 …  working          │  #12  review the pedr plan                    │
--     │ ---- TRAIL ---- 08:40Z #11 → #12 prompt…  │ ---- GOAL / PLAN / PROGRESS / ARRIVED ----    │
--     │ ---- OPEN / AROUND #12 / RECENT ----      │ ---- LINKS ---- → ← ~ ★ ⚒                     │
--     ├─ SENSE wifi H264 ─────────── 10/10 ───────┤ ---- WORK / CONVERSATION ----                 │
--     │ 2026-12-01 08:41Z 📋 copied an image → 👁  │                                               │
--     │ 2026-12-01 08:41Z 👁 saw the copied image: │                                               │
--     ├─ GEOY ● working #12 · turn 3/8 ─ ⚡ :8080 ─┴─ LLM gemma-4… ──────────────────────────────┤
--     │ moves, actions, replies; input last       │ geoy's LLM (thinking dimmed)                  │
--     └───────────────────────────────────────────┴───────────────────────────────────────────────┘
--
--   :Geoy        attach (start geoyd when needed) / go to the geoy tab / back       (geoy1, geoyk)
--   :GeoyAsk <text> · :GeoyWake (sense, locate again) · :GeoyDetach (close the tab; geoy lives on)
--   :GeoySleep   stop geoyd (geoy sleeps until :Geoy or the next login)
--
-- Options: g:geoy_python (python3), g:geoy_args (list, used when the TUI starts geoyd), g:geoy_memory
--          (~/echo-home/memory/geoy/<host>), g:geoy_left_width (0.42), g:geoy_life_height (0.55 of the top),
--          g:geoy_bottom_height (rows or a fraction; 0.32), g:geoy_llm_width (0.45), g:geoy_toggle_key,
--          g:geoy_no_autostart.
-- In the tab: <Tab>/<S-Tab> panes · q back to your tab · i the input · <C-c> cancel the cycle.
-- LIFE / NODE: <CR> show the node of the line in NODE · g geoy goes there · c NODE back to where geoy is ·
--          o the node's work folder · t its trace. SENSE: a ask geoy about the line · y yank it.
-- SENSE header: 👁 n = images waiting for geoy's eye (the multimodal LLM) · 👁 ✗ = the LLM has no vision.

local MODNAME = ...

do -- sourced again: a live session keeps going (its tab is shown)
  local old = package.loaded.geoy
  if MODNAME == nil and type(old) == "table" then
    if type(old.running) == "function" and old.running() then
      if not vim.g.geoy_no_autostart then old.show() end
      return old
    end
    if type(old.detach) == "function" then pcall(old.detach) end
  end
end

local M = {}
local api, fn, uv = vim.api, vim.fn, (vim.uv or vim.loop)

local SCRIPT_DIR = fn.fnamemodify(debug.getinfo(1, "S").source:sub(2), ":p:h")
local NS = api.nvim_create_namespace("geoy")
local NS_VIEW = api.nvim_create_namespace("geoy_view")
local NS_PROMPT = api.nvim_create_namespace("geoy_prompt")
local PROMPT_CHIP = " GEOY "
local PROMPT = PROMPT_CHIP .. " "
local ORDER = { "life", "node", "sense", "chat", "log" }
local KEEP = { sense = 2500, log = 6000, chat = 8000 }
local EDGE = { OPEN = "Open", WORKING = "Work", WAITING = "Wait", PAUSED = "Old", DONE = "Up", DORMANT = "Old" }
local S -- the session; nil when not attached

-- ---------------------------------------------------------------- highlights (light first: solarized8_high)
local function set_hl()
  local d = function(name, spec) spec.default = true; api.nvim_set_hl(0, name, spec) end
  local light = vim.o.background == "light"
  local P = light and {
    Main = { bar = "#e6e9c0", fg = "#3c3a0a", badge = "#79740e", on = "#fbf1c7", cbar = 230, cfg = 58, cb = 100, con = 230,
      mid = "#baba79", mfg = "#2a2806", cmid = 144, cmfg = 58 },
    Llm = { bar = "#cadbea", fg = "#0b2e3a", badge = "#076678", on = "#fbf1c7", cbar = 153, cfg = 23, cb = 24, con = 230,
      mid = "#7cacbc", mfg = "#08242e", cmid = 109, cmfg = 23 },
    Life = { bar = "#e7d6e6", fg = "#3a1838", badge = "#8f3f71", on = "#fbf1c7", cbar = 225, cfg = 53, cb = 96, con = 230,
      mid = "#c49ac0", mfg = "#2a1028", cmid = 182, cmfg = 53 },
    Node = { bar = "#f6dcc4", fg = "#4a2205", badge = "#af3a03", on = "#fbf1c7", cbar = 223, cfg = 52, cb = 130, con = 230,
      mid = "#da9b76", mfg = "#3a1a04", cmid = 173, cmfg = 52 },
    Sense = { bar = "#d5e6d3", fg = "#1d3b2a", badge = "#427b58", on = "#fbf1c7", cbar = 194, cfg = 22, cb = 29, con = 230,
      mid = "#9cc3a4", mfg = "#10261a", cmid = 108, cmfg = 22 },
  } or {
    Main = { bar = "#32361a", fg = "#e0e8b0", badge = "#b8bb26", on = "#1d2021", cbar = 58, cfg = 187, cb = 142, con = 234,
      mid = "#5a5e1e", mfg = "#f0f4c8", cmid = 58, cmfg = 230 },
    Llm = { bar = "#2a3b48", fg = "#d5e4ee", badge = "#83a598", on = "#1d2021", cbar = 17, cfg = 189, cb = 109, con = 234,
      mid = "#455b60", mfg = "#e4eff6", cmid = 66, cmfg = 195 },
    Life = { bar = "#43304a", fg = "#f0d8e8", badge = "#d3869b", on = "#1d2021", cbar = 53, cfg = 225, cb = 175, con = 234,
      mid = "#6e4a68", mfg = "#fae8f4", cmid = 96, cmfg = 225 },
    Node = { bar = "#45301c", fg = "#f6dcc4", badge = "#fe8019", on = "#1d2021", cbar = 94, cfg = 223, cb = 208, con = 234,
      mid = "#7c481b", mfg = "#fde8d4", cmid = 130, cmfg = 230 },
    Sense = { bar = "#263b30", fg = "#cfe8d0", badge = "#8ec07c", on = "#1d2021", cbar = 22, cfg = 194, cb = 108, con = 234,
      mid = "#456b52", mfg = "#e6f4e2", cmid = 65, cmfg = 194 },
  }
  local function dark(p)
    if light then return { bg = p.fg, fg = p.bar, bold = true, ctermbg = p.cfg, ctermfg = p.cbar, cterm = { bold = true } } end
    return { bg = p.on, fg = p.badge, bold = true, ctermbg = p.con, ctermfg = p.cb, cterm = { bold = true } }
  end
  for name, p in pairs(P) do
    d("Geoy" .. name .. "Bar", { bg = p.bar, fg = p.fg, ctermbg = p.cbar, ctermfg = p.cfg })
    d("Geoy" .. name .. "Badge", { bg = p.badge, fg = p.on, bold = true, ctermbg = p.cb, ctermfg = p.con, cterm = { bold = true } })
    d("Geoy" .. name .. "Dark", dark(p))
    d("Geoy" .. name .. "Mid", { bg = p.mid, fg = p.mfg, bold = true, ctermbg = p.cmid, ctermfg = p.cmfg, cterm = { bold = true } })
  end
  d("GeoyPrompt", dark(P.Main))
  local C = light and { orange = "#af3a03", grey = "#7c6f64", fg = "#3c3836", aqua = "#427b58", yellow = "#b57614",
    green = "#79740e", red = "#9d0006", blue = "#076678", purple = "#8f3f71", cyan = "#0e6e8c" }
    or { orange = "#fe8019", grey = "#a89984", fg = "#ebdbb2", aqua = "#8ec07c", yellow = "#fabd2f", green = "#b8bb26",
      red = "#fb4934", blue = "#83a598", purple = "#d3869b", cyan = "#7fd4ff" }
  local function fg(name, col, cterm, extra)
    local spec = { fg = col, ctermfg = cterm }
    for k, v in pairs(extra or {}) do spec[k] = v end
    if spec.bold then spec.cterm = { bold = true } end
    if spec.italic then spec.cterm = vim.tbl_extend("force", spec.cterm or {}, { italic = true }) end
    d(name, spec)
  end
  fg("GeoySection", C.orange, 208, { bold = true })
  fg("GeoyLabel", C.grey, 246, { bold = true })
  fg("GeoyNodeId", C.blue, 109, { bold = true })
  fg("GeoyTitle", C.fg, light and 237 or 223, { bold = true })
  fg("GeoyMove", C.purple, 175, { bold = true })
  fg("GeoyUser", C.blue, 109, { bold = true })
  fg("GeoySay", C.aqua, 108)
  fg("GeoyAsk", C.orange, 208, { bold = true })
  fg("GeoyFact", C.yellow, 214)
  fg("GeoyNotable", C.aqua, 108, { bold = true })
  fg("GeoyCurious", C.purple, 175, { bold = true })
  fg("GeoyWarn", C.orange, 208, { bold = true })
  fg("GeoyOpen", C.cyan, 31, { bold = true })
  fg("GeoyWorking", C.yellow, 214, { bold = true })
  fg("GeoyWaiting", C.orange, 208, { bold = true })
  fg("GeoyPaused", C.grey, 246, { bold = true })
  fg("GeoyDone", C.green, 142, { bold = true })
  fg("GeoyThink", light and "#8a8a7a" or "#7c7a70", 244, { italic = true })
  d("GeoyDim", { link = "Comment" })
  -- edge chips: a dark background, a bright text per state; the value in the same colours inverted
  for name, c in pairs({
    Up = { "#1f3d1f", "#b8f56a", 22, 154 }, Work = { "#3d3510", "#ffd75f", 58, 221 },
    Wait = { "#4a2a0a", "#ffaf5f", 94, 215 }, Warn = { "#4a1414", "#ff6b6b", 52, 203 },
    Old = { "#303030", "#bcbcbc", 236, 250 }, Open = { "#102f45", "#7fd4ff", 24, 117 },
  }) do
    d("GeoyEdge" .. name, { bg = c[1], fg = c[2], bold = true, ctermbg = c[3], ctermfg = c[4], cterm = { bold = true } })
    d("GeoyEdge" .. name .. "Inv", { bg = c[2], fg = c[1], bold = true, ctermbg = c[4], ctermfg = c[3], cterm = { bold = true } })
  end
end
set_hl()
api.nvim_create_autocmd("ColorScheme", { callback = set_hl })

local function valid_win(w) return w and api.nvim_win_is_valid(w) end
local function valid_buf(b) return b and api.nvim_buf_is_valid(b) end
local function nn(v) return v ~= nil and v ~= vim.NIL end
local function notify(msg, level) vim.notify("geoy: " .. msg, level or vim.log.levels.INFO) end
local function esc(s) return (tostring(s or ""):gsub("%%", "%%%%")) end
local function in_tab() return S ~= nil and S.tab ~= nil and api.nvim_tabpage_is_valid(S.tab) and api.nvim_get_current_tabpage() == S.tab end
local function win_in_tab(w) return valid_win(w) and S.tab ~= nil and api.nvim_win_get_tabpage(w) == S.tab end

api.nvim_set_decoration_provider(NS_PROMPT, {
  on_win = function(_, _, buf) return S ~= nil and S.bufs ~= nil and buf == S.bufs.chat end,
  on_line = function(_, _, buf, row)
    if row ~= api.nvim_buf_line_count(buf) - 1 then return end
    local line = api.nvim_buf_get_lines(buf, row, row + 1, false)[1] or ""
    if line:sub(1, #PROMPT) == PROMPT then
      api.nvim_buf_set_extmark(buf, NS_PROMPT, row, 0, { end_col = #PROMPT_CHIP, hl_group = "GeoyPrompt", ephemeral = true, priority = 200 })
    end
  end,
})

local function home()
  local h = vim.g.geoy_memory
  if not h or h == "" then
    local host = vim.env.GEOY_HOST or fn.hostname():match("^[^.]+")
    h = vim.env.GEOY_HOME or ("~/echo-home/memory/geoy/" .. host)
  end
  return fn.fnamemodify(fn.expand(h), ":p"):gsub("/$", "")
end

local function send(msg)
  if S and S.ch then pcall(fn.chansend, S.ch, vim.json.encode(msg) .. "\n") end
end

-- ---------------------------------------------------------------- pane text
local function scroll_to_end(buf)
  for _, w in ipairs(api.nvim_list_wins()) do
    if api.nvim_win_get_buf(w) == buf and w ~= api.nvim_get_current_win() then
      pcall(api.nvim_win_set_cursor, w, { api.nvim_buf_line_count(buf), 0 })
    end
  end
end

local function trim(key)
  local buf, keep = S.bufs[key], KEEP[key]
  local n = api.nvim_buf_line_count(buf)
  if keep and n > keep + 200 then
    local cut = n - keep
    vim.bo[buf].modifiable = true
    api.nvim_buf_set_lines(buf, 0, cut, false, {})
    if key ~= "chat" then vim.bo[buf].modifiable = false end
    if key == "log" and S.raw_row then S.raw_row = S.raw_row - cut; if S.raw_row < 0 then S.raw_row = nil end; S.raw_mark = nil end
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
  trim(key)
  if not S.batching then scroll_to_end(buf) end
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
  if not S.batching then scroll_to_end(buf) end
end

-- ---------------------------------------------------------------- headers (chips)
local function fit(s, width)
  if fn.strdisplaywidth(s) <= width then return s end
  local n = fn.strchars(s)
  while n > 0 and fn.strdisplaywidth(fn.strcharpart(s, 0, n)) > width - 1 do n = n - 1 end
  return fn.strcharpart(s, 0, n) .. "…"
end

--- Badge, then chips {text, "Mid"|"Dark"|"Bar", shrinks} or edge pairs {label, stat = group, value = v}; the Bar to the edge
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
  local out, last = { "%#Geoy" .. color .. "Badge#" .. esc(head) }, "Badge"
  for _, p in ipairs(parts) do
    if p.stat then
      out[#out + 1] = "%#" .. p.stat .. "# " .. esc(p[1]) .. " %#" .. p.stat .. "Inv# " .. esc(tostring(p.value)) .. " "
      last = "stat"
    elseif p[1] ~= "" then
      local text = p[3] and fit(p[1], math.max(1, api.nvim_win_get_width(w) - fixed - 2)) or p[1]
      out[#out + 1] = "%#Geoy" .. color .. p[2] .. "# " .. esc(text) .. " "
      last = p[2]
    end
  end
  if last ~= "Bar" then out[#out + 1] = "%#Geoy" .. color .. "Bar#" end
  return table.concat(out)
end

local function power_text()
  local l = S and S.state and S.state.llm
  if type(l) ~= "table" then return "⚡ …" end
  return (l.up and "⚡ :" or "⚡ off :") .. tostring(l.port)
end

local function main_chips()
  local st = S.state or {}
  local mid
  if not S.ch then
    mid = S.connecting and "… waking geoy" or "✖ detached"
  elseif nn(st.cycle) then
    local c = st.cycle
    mid = "● " .. tostring(st.phase ~= "" and st.phase or "working") .. " #" .. tostring(c.n) .. " · " .. tostring(c.origin)
  elseif st.fsm == "dwelling" then
    mid = "○ at #" .. tostring(nn(st.here) and st.here.n or "?")
  else
    mid = "👀 " .. tostring(nn(st.phase) and st.phase ~= "" and st.phase or st.fsm or "…")
  end
  local rest = {}
  if nn(st.approval) then rest[#rest + 1] = "❓ y/n/a" end
  if nn(st.question) then rest[#rest + 1] = "❓ geoy asks" end
  if (st.queue or 0) > 0 then rest[#rest + 1] = st.queue .. " queued" end
  if st.auto then rest[#rest + 1] = "AUTO" end
  if st.life == false then rest[#rest + 1] = "life off" end
  return { { mid, "Mid" }, { power_text(), "Dark" }, { table.concat(rest, " · "), "Bar", true } }
end

local function llm_chips()
  local l = S.state and type(S.state.llm) == "table" and S.state.llm or {}
  if not l.up then return { { "no LLM answers on :" .. tostring(l.port or "?"), "Mid", true } } end
  return { { fn.fnamemodify(tostring(l.model or "?"), ":t") .. (l.vision and " · vision" or ""), "Mid", true },
    { power_text(), "Dark" }, { S.state.think and "💭 thinking" or "", "Bar" } }
end

local function refresh_bars()
  if not S then return end
  local st = S.state or {}
  local W = S.wins
  if valid_win(W.chat) then vim.wo[W.chat].winbar = chips("Main", "GEOY", main_chips(), W.chat) end
  if valid_win(W.log) then vim.wo[W.log].winbar = chips("Llm", "LLM", llm_chips(), W.log) end
  if valid_win(W.life) then
    local v = S.views.life or {}
    local mg = st.mg or "?"
    vim.wo[W.life].winbar = chips("Life", "LIFE", {
      { nn(v.title) and tostring(v.title) or "", "Mid", true },
      { "MG", stat = "GeoyEdge" .. (mg == "up" and "Up" or mg == "sync" and "Work" or "Old"), value = mg },
      { "🌱 " .. tostring(st.nodes or 0), "Dark" },
    }, W.life)
  end
  if valid_win(W.node) then
    local v = S.views.node or {}
    local parts = { { nn(v.title) and tostring(v.title) or "", "Mid", true } }
    if nn(v.chip) then
      parts[#parts + 1] = { tostring(v.chip[1]), stat = "GeoyEdge" .. (EDGE[v.chip[1]] or "Old"), value = tostring(v.chip[2]) }
    end
    if nn(v.here) and not v.here then parts[#parts + 1] = { "viewing", "Dark" } end
    vim.wo[W.node].winbar = chips("Node", "NODE", parts, W.node)
  end
  if valid_win(W.sense) then
    local se = type(st.senses) == "table" and st.senses or {}
    local eye = type(st.eye) == "table" and st.eye or {}
    local eye_chip = ""
    if not eye.vision then eye_chip = "👁 ✗" elseif (eye.queue or 0) > 0 then eye_chip = "👁 " .. eye.queue end
    vim.wo[W.sense].winbar = chips("Sense", "SENSE", {
      { nn(st.env) and tostring(st.env) or "", "Mid", true },
      { eye_chip, "Dark" },
      { tostring(se.ok or 0) .. "/" .. tostring(se.all or 0), "Dark" },
      { (st.arrivals or 0) > 0 and (st.arrivals .. " arrived") or "", "Bar" },
    }, W.sense)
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

local COLOR = { life = "Life", node = "Node", sense = "Sense", chat = "Main", log = "Llm" }

local function sizes()
  if not (S and in_tab()) then return end
  local W = S.wins
  local avail = vim.o.lines - vim.o.cmdheight - 1
  local h = math.max(6, math.min(frac(vim.g.geoy_bottom_height, 0.32, avail), avail - 10))
  local cols = vim.o.columns
  for _, k in ipairs({ "chat", "log" }) do
    if valid_win(W[k]) then vim.wo[W[k]].winfixheight = false; pcall(api.nvim_win_set_height, W[k], h); vim.wo[W[k]].winfixheight = true end
  end
  if valid_win(W.log) then pcall(api.nvim_win_set_width, W.log, frac(vim.g.geoy_llm_width, 0.45, cols)) end
  if valid_win(W.life) then pcall(api.nvim_win_set_width, W.life, frac(vim.g.geoy_left_width, 0.42, cols)) end
  local top = avail - h - 1
  if valid_win(W.life) and valid_win(W.sense) then
    vim.wo[W.life].winfixheight = false
    pcall(api.nvim_win_set_height, W.life, math.max(4, frac(vim.g.geoy_life_height, 0.55, top)))
  end
end

local function layout()
  if not S then return end
  if not (S.tab and api.nvim_tabpage_is_valid(S.tab)) then
    vim.cmd("tabnew")
    S.tab = api.nvim_get_current_tabpage()
    local scratch = api.nvim_get_current_buf()
    local w = api.nvim_get_current_win()
    api.nvim_win_set_buf(w, S.bufs.life)
    if api.nvim_buf_get_name(scratch) == "" and scratch ~= S.bufs.life then pcall(api.nvim_buf_delete, scratch, { force = true }) end
    S.wins = { life = w }
  end
  if not in_tab() then return end
  local W = S.wins
  for _, k in ipairs(ORDER) do if W[k] and not win_in_tab(W[k]) then W[k] = nil end end
  if not W.life then W.life = api.nvim_open_win(S.bufs.life, false, { split = "above", win = -1 }) end
  if not W.chat then
    W.chat = api.nvim_open_win(S.bufs.chat, false, { split = "below", win = -1 })
    pcall(api.nvim_win_set_cursor, W.chat, { api.nvim_buf_line_count(S.bufs.chat), 0 })
  end
  if not W.log then
    W.log = api.nvim_open_win(S.bufs.log, false, { split = "right", win = W.chat })
    pcall(api.nvim_win_set_cursor, W.log, { api.nvim_buf_line_count(S.bufs.log), 0 })
  end
  if not W.node then W.node = api.nvim_open_win(S.bufs.node, false, { split = "right", win = W.life }) end
  if not W.sense then
    W.sense = api.nvim_open_win(S.bufs.sense, false, { split = "below", win = W.life })
    pcall(api.nvim_win_set_cursor, W.sense, { api.nvim_buf_line_count(S.bufs.sense), 0 })
  end
  for k, w in pairs(W) do
    if valid_win(w) then
      pane_opts(w, k == "chat" or k == "log" or k == "node")
      if k == "life" or k == "node" then vim.wo[w].cursorline = true end
      vim.wo[w].winhighlight = ("WinBar:Geoy%sBar,WinBarNC:Geoy%sBar"):gsub("%%s", COLOR[k])
    end
  end
  sizes()
  refresh_bars()
end

-- ---------------------------------------------------------------- views
local function set_view(msg)
  local key = msg.pane
  local buf = S.bufs[key]
  if not valid_buf(buf) then return end
  S.views[key] = msg
  local cur = {}
  for _, w in ipairs(api.nvim_list_wins()) do
    if api.nvim_win_get_buf(w) == buf then cur[w] = api.nvim_win_get_cursor(w) end
  end
  vim.bo[buf].modifiable = true
  api.nvim_buf_set_lines(buf, 0, -1, false, msg.lines or {})
  vim.bo[buf].modifiable = false
  api.nvim_buf_clear_namespace(buf, NS_VIEW, 0, -1)
  for _, h in ipairs(msg.hls or {}) do
    pcall(api.nvim_buf_set_extmark, buf, NS_VIEW, h[1], h[2], { end_col = h[3], hl_group = h[4], priority = 70 })
  end
  local n = api.nvim_buf_line_count(buf)
  for w, c in pairs(cur) do pcall(api.nvim_win_set_cursor, w, { math.min(c[1], n), 0 }) end
  refresh_bars()
end

local function row_node(key)
  local w = S and S.wins[key]
  local v = S and S.views[key]
  if not (valid_win(w) and v and nn(v.rows)) then return nil end
  local row = api.nvim_win_get_cursor(w)[1] - 1
  return tonumber(v.rows[tostring(row)])
end

-- ---------------------------------------------------------------- daemon messages
local on_message
local function handle(msg)
  local t = msg.t
  if t == "w" then
    local b = (msg.b == "log" or msg.b == "sense") and msg.b or "chat"
    if msg.raw then
      append_raw(b, msg.text, nn(msg.hl) and msg.hl or nil)
    else
      if msg.eos then S.raw_row = nil end
      if not msg.eos or (msg.text or "") ~= "" then append(b, msg.text, nn(msg.hl) and msg.hl or nil) end
    end
  elseif t == "state" then
    S.state = msg
    refresh_bars()
  elseif t == "view" then
    set_view(msg)
  elseif t == "batch" then
    S.batching = true
    for _, m in ipairs(msg.items or {}) do on_message(m) end
    S.batching = false
    for _, k in ipairs({ "chat", "log", "sense" }) do scroll_to_end(S.bufs[k]) end
  elseif t == "hello" then
    S.hello = msg
    for _, k in ipairs({ "chat", "log", "sense" }) do
      local b = S.bufs[k]
      vim.bo[b].modifiable = true
      api.nvim_buf_set_lines(b, 0, k == "chat" and -2 or -1, false, {})
      if k ~= "chat" then vim.bo[b].modifiable = false end
      api.nvim_buf_clear_namespace(b, NS, 0, -1)
    end
    S.raw_row, S.raw_mark = nil, nil
  elseif t == "show" then
    if not in_tab() then notify((S.state and (nn(S.state.approval) and S.state.approval or S.state.question)) or "geoy needs you",
      vim.log.levels.WARN) end
  elseif t == "bye" then
    append("chat", "geoy sleeps (" .. tostring(msg.why or "") .. "). :Geoy wakes it.", "Comment")
  end
end
on_message = function(msg)
  local ok, err = pcall(handle, msg)
  if not ok then append("log", "frontend error: " .. tostring(err), "ErrorMsg") end
end

local function on_data(_, data)
  if not S then return end
  if #data == 1 and data[1] == "" then -- EOF: geoyd closed the socket
    vim.schedule(function()
      if S and S.ch then
        S.ch = nil
        append("chat", "✖ detached: geoyd is gone (:Geoy starts it again)", "WarningMsg")
        refresh_bars()
      end
    end)
    return
  end
  data[1] = (S.partial or "") .. data[1]
  S.partial = table.remove(data)
  for _, line in ipairs(data) do
    if line ~= "" then
      local ok, msg = pcall(vim.json.decode, line)
      if ok and type(msg) == "table" then on_message(msg) end
    end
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
    pcall(api.nvim_win_set_cursor, w, { api.nvim_buf_line_count(S.bufs.chat), 0 })
    vim.cmd("startinsert!")
  else
    vim.cmd("stopinsert")
  end
end

local function cycle(delta)
  if not (S and in_tab()) then return end
  local list = {}
  for _, k in ipairs(ORDER) do if valid_win(S.wins[k]) then list[#list + 1] = k end end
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
  end
end

function M.toggle()
  if not S then return M.start() end
  if not S.ch and not S.connecting then M.connect(true) end
  if in_tab() then return M.back() end
  M.show()
end

-- ---------------------------------------------------------------- keys and buffers
local function submit(text)
  text = vim.trim(text or "")
  if text == "" then return end
  if not (S and S.ch) then return notify("not attached (:Geoy)", vim.log.levels.WARN) end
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

local function view_keys(b, key)
  local o = { buffer = b, silent = true, nowait = true }
  vim.keymap.set("n", "<CR>", function()
    local n = row_node(key)
    if n then send({ t = "op", op = "view", n = n }) else notify("no node on this line") end
  end, o)
  vim.keymap.set("n", "g", function()
    local n = row_node(key) or (key == "node" and S.views.node and tonumber(S.views.node.n))
    if not n then return notify("no node on this line") end
    if fn.confirm("geoy: go to #" .. n .. "? (geoy moves there)", "&yes\n&no", 2) == 1 then send({ t = "op", op = "go", n = n }) end
  end, o)
  vim.keymap.set("n", "c", function() send({ t = "op", op = "here" }) end, o)
  vim.keymap.set("n", "r", function() send({ t = "op", op = "refresh" }) end, o)
  vim.keymap.set("n", "o", function()
    local v = S.views.node
    if v and nn(v.work) then vim.cmd("tabnew " .. fn.fnameescape(v.work)) end
  end, o)
  vim.keymap.set("n", "t", function()
    local v = S.views.node
    if v and nn(v.trace) then vim.cmd("tabnew " .. fn.fnameescape(v.trace)) end
  end, o)
end

local function sense_keys(b)
  local o = { buffer = b, silent = true, nowait = true }
  vim.keymap.set("n", "a", function()
    local line = vim.trim(api.nvim_get_current_line())
    M.focus("chat")
    if line ~= "" then vim.schedule(function() api.nvim_feedkeys("about “" .. line .. "”: ", "n", false) end) end
  end, o)
  vim.keymap.set("n", "y", function()
    local line = api.nvim_get_current_line()
    fn.setreg('"', line); fn.setreg("+", line); notify("yanked")
  end, o)
end

local function create_buffers()
  local chat = api.nvim_create_buf(false, true)
  vim.bo[chat].buftype = "prompt"
  vim.bo[chat].bufhidden = "hide"
  vim.bo[chat].filetype = "geoychat"
  pcall(api.nvim_buf_set_name, chat, "geoy://geoy")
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
  for key, name in pairs({ log = "llm", sense = "sense", life = "life", node = "node" }) do
    local b = api.nvim_create_buf(false, true)
    vim.bo[b].bufhidden = "hide"
    vim.bo[b].filetype = "geoy" .. key
    vim.bo[b].modifiable = false
    pcall(api.nvim_buf_set_name, b, "geoy://" .. name)
    bufs[key] = b
    common_keys(b)
  end
  common_keys(chat)
  view_keys(bufs.life, "life")
  view_keys(bufs.node, "node")
  sense_keys(bufs.sense)
  return bufs
end

-- ---------------------------------------------------------------- lifecycle: attach, start geoyd, detach
local function normalize_args(args)
  args = args or vim.g.geoy_args or { "--port", tostring(vim.g.LMSH_PORT or 8080) }
  if type(args) == "string" then args = vim.split(args, "%s+", { trimempty = true }) end
  local out = {}
  for _, a in ipairs(args) do out[#out + 1] = tostring(a) end
  local ok, bus = pcall(function()
    return package.loaded.gml8bus or dofile(fn.fnamemodify(SCRIPT_DIR, ":h") .. "/gmlama/gml8bus.lua")
  end)
  if ok and type(bus) == "table" and bus.resolve_args then out = bus.resolve_args(out, { by = "geoy" }) end
  return out
end

local function sock_path()
  local f = io.open(S.home .. "/run/geoyd.sockpath", "r")
  if f then
    local p = vim.trim(f:read("*a") or "")
    f:close()
    if p ~= "" then return p end
  end
  return S.home .. "/run/geoyd.sock"
end

local function try_connect()
  local path = sock_path()
  if fn.filereadable(path) == 0 and fn.getftype(path) ~= "socket" then return false end
  local ok, ch = pcall(fn.sockconnect, "pipe", path, { on_data = on_data })
  if ok and type(ch) == "number" and ch > 0 then
    S.ch = ch
    S.partial = nil
    return true
  end
  return false
end

function M.start_daemon(args)
  local py = vim.g.geoy_python or "python3"
  local cmd = { py, "-u", SCRIPT_DIR .. "/geoyd.py", "--memory", S.home }
  vim.list_extend(cmd, normalize_args(args))
  local job = fn.jobstart(cmd, { detach = true, cwd = fn.expand("~"), env = { PYTHONIOENCODING = "utf-8" } })
  if job <= 0 then
    notify("cannot start " .. table.concat(cmd, " "), vim.log.levels.ERROR)
    return false
  end
  append("chat", "starting geoyd: " .. table.concat(cmd, " "), "Comment")
  return true
end

function M.connect(start, args)
  if try_connect() then refresh_bars(); return true end
  if not start then return false end
  if not M.start_daemon(args) then return false end
  S.connecting = true
  refresh_bars()
  local tries = 0
  local timer = uv.new_timer()
  timer:start(300, 300, vim.schedule_wrap(function()
    tries = tries + 1
    if not S then timer:stop(); timer:close(); return end
    if try_connect() or tries > 60 then
      timer:stop(); timer:close()
      S.connecting = false
      if not S.ch then append("chat", "✘ geoyd did not come up: see " .. S.home .. "/run/geoyd.log", "ErrorMsg") end
      refresh_bars()
    end
  end))
  return true
end

function M.start(args, opts)
  opts = opts or {}
  if S then
    if not S.ch and not S.connecting then M.connect(true, args) end
    if opts.show ~= false then M.toggle() end
    return
  end
  S = { bufs = create_buffers(), wins = {}, views = {}, state = {}, home = home(),
    prev_tab = api.nvim_get_current_tabpage(), anchor = api.nvim_get_current_win() }
  M.connect(true, args)
  if opts.show ~= false then M.show() end
end

function M.detach()
  if not S then return end
  if S.ch then pcall(fn.chanclose, S.ch) end
  S.ch = nil
  if S.tab and api.nvim_tabpage_is_valid(S.tab) and #api.nvim_list_tabpages() > 1 then
    M.back()
    pcall(function() vim.cmd("tabclose " .. api.nvim_tabpage_get_number(S.tab)) end)
  end
  for _, b in pairs(S.bufs) do if valid_buf(b) then pcall(api.nvim_buf_delete, b, { force = true }) end end
  S = nil
end

function M.sleep()
  if not S then M.start(nil, { show = false }) end
  if not (S and S.ch) then return notify("geoyd is not running") end
  if fn.confirm("geoy: put geoy to sleep (stop geoyd)? It wakes with :Geoy or at the next login.", "&yes\n&no", 2) == 1 then
    send({ t = "stop" })
  end
end

function M.ask(text)
  if not S then M.start(nil, { show = false }) end
  if S.ch then return submit(text) end
  vim.defer_fn(function() submit(text) end, 3000)
end

function M.running() return S ~= nil end
M._session = function() return S end

local cmd = api.nvim_create_user_command
cmd("Geoy", function(o) if not S then return M.start(#o.fargs > 0 and o.fargs or nil) end M.toggle() end,
  { nargs = "*", desc = "Attach to geoy (start geoyd) / go to its tab / back" })
cmd("GeoyAsk", function(o) M.ask(o.args) end, { nargs = "+", desc = "Tell geoy something" })
cmd("GeoyWake", function() if not S then M.start(nil, { show = false }) end send({ t = "op", op = "wake" }) end,
  { desc = "geoy senses and locates itself again" })
cmd("GeoyDetach", function() M.detach() end, { desc = "Close the geoy tab (geoy lives on)" })
cmd("GeoySleep", function() M.sleep() end, { desc = "Stop geoyd" })

if vim.g.geoy_toggle_key then
  vim.keymap.set({ "n", "i", "t" }, vim.g.geoy_toggle_key, function()
    if fn.mode() == "t" or fn.mode() == "i" then vim.cmd("stopinsert") end
    M.toggle()
  end, { silent = true, desc = "geoy tab: go / back" })
end

local aug = api.nvim_create_augroup("geoy", { clear = true })
api.nvim_create_autocmd("VimResized", { group = aug, callback = function() if in_tab() then sizes() end end })
api.nvim_create_autocmd("TabEnter", { group = aug, callback = function() if in_tab() then layout() end end })
api.nvim_create_autocmd("TabClosed", { group = aug, callback = function()
  if S and S.tab and not api.nvim_tabpage_is_valid(S.tab) then S.tab, S.wins = nil, {} end
end })
api.nvim_create_autocmd("WinEnter", { group = aug, callback = function()
  if S and in_tab() and api.nvim_get_current_win() ~= S.wins.chat and fn.mode() == "i" then vim.cmd("stopinsert") end
end })
api.nvim_create_autocmd("WinClosed", { group = aug, callback = function(ev)
  if not S then return end
  local w = tonumber(ev.match)
  for key, x in pairs(S.wins) do if x == w then S.wins[key] = nil end end
end })

package.loaded.geoy = M

-- `:source geoy.lua` (geoy1) attaches and opens the tab, unless g:geoy_no_autostart is set.
if MODNAME == nil and not vim.g.geoy_no_autostart then M.start() end

return M
