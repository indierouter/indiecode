local M = {}
local api = vim.api
local sessions = {}
local MAX_REQUEST = 1024 * 1024
local MAX_RESPONSE = 8 * MAX_REQUEST
local config = { executable = 'ic', plan = true }

local function notify(text, level)
  vim.notify(text, level or vim.log.levels.INFO, { title = 'Indiecode' })
end

local function valid_resume_id(resume)
  return type(resume) == 'string' and #resume <= 128 and resume:match('^[A-Za-z0-9][A-Za-z0-9_.-]*$') ~= nil
end

local function create_buffer()
  local buf = api.nvim_create_buf(false, true)
  vim.bo[buf].modifiable = false
  vim.bo[buf].filetype = 'markdown'
  return buf
end

local function output(client, text)
  if type(text) ~= 'string' or not api.nvim_buf_is_valid(client.buffer) then return end
  local buf = client.buffer
  local count = api.nvim_buf_line_count(buf)
  local tail = api.nvim_buf_get_lines(buf, count - 1, count, false)[1] or ''
  local lines = vim.split(tail .. text:gsub('\r', ''):gsub('%z', ''), '\n', { plain = true })
  lines = vim.list_slice(lines, math.max(1, #lines - 1999))
  for i, line in ipairs(lines) do
    if #line > 8192 then lines[i] = vim.fn.strcharpart(line, 0, 2048) .. ' …' end
  end
  vim.bo[buf].modifiable = true
  api.nvim_buf_set_lines(buf, count - 1, count, false, lines)
  local excess = api.nvim_buf_line_count(buf) - 2000
  if excess > 0 then api.nvim_buf_set_lines(buf, 0, excess, false, {}) end
  vim.bo[buf].modifiable = false
  for _, window in ipairs(vim.fn.win_findbuf(buf)) do
    api.nvim_win_set_cursor(window, { api.nvim_buf_line_count(buf), 0 })
  end
end

local function show(client)
  if not api.nvim_buf_is_valid(client.buffer) then
    client.buffer = create_buffer()
  end
  if vim.fn.bufwinid(client.buffer) ~= -1 then return end
  local current = api.nvim_get_current_win()
  vim.cmd('botright 12split')
  api.nvim_win_set_buf(0, client.buffer)
  api.nvim_set_current_win(current)
end

local function stop(client)
  if client.closing then return end
  client.closing = true
  if sessions[client.cwd] == client then sessions[client.cwd] = nil end
  if client.active and client.ready then
    local abort = { id = client.sequence + 1, method = 'abort', target = client.active }
    pcall(client.process.write, client.process, vim.json.encode(abort) .. '\n')
  end
  pcall(client.process.write, client.process, nil)
  vim.defer_fn(function()
    if not client.process:is_closing() then pcall(client.process.kill, client.process, 9) end
  end, 3000)
end

local function handle_line(client, line)
  local ok, packet = pcall(vim.json.decode, line)
  if not ok then
    output(client, line .. '\n')
    return
  end
  if type(packet) ~= 'table' then return end
  if packet.type == 'ready' then
    if client.ready or packet.protocol ~= 1 or type(packet.session_id) ~= 'string' then
      output(client, '\n[Unexpected Indiecode RPC handshake]\n')
      stop(client)
      return
    end
    client.ready = true
    output(client, '[session ' .. packet.session_id .. ']\n')
    if client.waiting then
      local waiting = client.waiting
      client.waiting = nil
      local write_ok, err = pcall(client.process.write, client.process, waiting)
      if not write_ok then
        notify(tostring(err), vim.log.levels.ERROR)
        stop(client)
      end
    end
  elseif packet.type == 'event' and client.active ~= nil and packet.id == client.active then
    local event = packet.event
    if type(event) == 'table' then
      if event.type == 'content_delta' and type(event.text) == 'string' then
        if event.text ~= '' then
          client.streamed = true
          output(client, event.text)
        end
      elseif event.type == 'tool_call' then
        client.streamed = false
        local name = type(event.name) == 'string' and event.name or tostring(event.name)
        output(client, '\n[tool ' .. name .. ']\n')
      elseif event.type == 'verification' then
        output(client, '\n[verification ' .. (event.ok == true and 'passed' or 'failed') .. ']\n')
      end
    end
  elseif packet.type == 'done' or packet.type == 'aborted' or packet.type == 'error' then
    if client.active ~= nil and packet.id == client.active then
      client.active = nil
      if packet.type == 'done' and type(packet.result) == 'string' and packet.result ~= '' and not client.streamed then
        output(client, packet.result)
      end
      client.streamed = false
    end
    local detail = type(packet.error) == 'string' and packet.error ~= '' and packet.error or packet.type
    output(client, '\n[' .. detail .. ']\n')
  elseif packet.type == 'status' then
    local status = (packet.active == nil or packet.active == vim.NIL) and 'idle' or 'working'
    local session_id = type(packet.session_id) == 'string' and packet.session_id or tostring(packet.session_id)
    output(client, '\n[' .. session_id .. ' · ' .. status .. ']\n')
  end
end

local function receive(client, data)
  if client.closing then return end
  local raw = client.part .. data
  local start = 1
  local lines = {}
  local oversized = false
  while true do
    local finish = raw:find('\n', start, true)
    if not finish then break end
    if finish - start + 1 > MAX_RESPONSE then
      oversized = true
      start = finish + 1
      break
    end
    lines[#lines + 1] = raw:sub(start, finish - 1)
    start = finish + 1
  end
  client.part = oversized and '' or raw:sub(start)
  for _, line in ipairs(lines) do
    if client.closing then return end
    local ok, err = pcall(handle_line, client, line)
    if not ok then
      notify('Indiecode RPC error: ' .. tostring(err), vim.log.levels.ERROR)
    end
  end
  if oversized and not client.closing then
    output(client, '\n[Indiecode response exceeds 8 MiB]\n')
    stop(client)
    return
  end
  if not client.closing and #client.part > MAX_RESPONSE then
    client.part = ''
    output(client, '\n[Indiecode response exceeds 8 MiB]\n')
    stop(client)
  end
end

local function start(cwd, resume)
  if sessions[cwd] then return sessions[cwd] end
  if resume ~= nil and not valid_resume_id(resume) then
    notify('Invalid Indiecode session ID', vim.log.levels.ERROR)
    return nil
  end
  local client = { cwd = cwd, sequence = 0, part = '', buffer = create_buffer() }
  local argv = { config.executable, '--rpc', '--no-extensions', '--cwd', cwd }
  if config.plan then argv[#argv + 1] = '--plan' end
  if resume ~= nil then argv[#argv + 1] = '--resume=' .. resume end
  local options = {
    cwd = cwd,
    stdin = true,
    stdout = function(err, data)
      if data then vim.schedule(function() receive(client, data) end) end
      if err then vim.schedule(function() output(client, tostring(err) .. '\n') end) end
    end,
    stderr = function(_, data)
      if data then vim.schedule(function() output(client, data) end) end
    end,
  }
  local ok, process = pcall(vim.system, argv, options, function(result)
    vim.schedule(function()
      if sessions[cwd] == client then sessions[cwd] = nil end
      if not client.closing then output(client, '\n[Indiecode exited ' .. result.code .. ']\n') end
    end)
  end)
  if not ok then
    api.nvim_buf_delete(client.buffer, { force = true })
    notify(tostring(process), vim.log.levels.ERROR)
    return nil
  end
  client.process = process
  sessions[cwd] = client
  vim.defer_fn(function()
    if sessions[cwd] == client and not client.ready then
      output(client, '\n[Indiecode did not become ready within 15 seconds]\n')
      stop(client)
    end
  end, 15000)
  return client
end

local function send(client, method, text)
  if method ~= 'prompt' and not client.ready then
    notify('The session is starting')
    return
  end
  if method == 'prompt' and client.active then
    notify('An Indiecode prompt is already running')
    return
  end
  if (method == 'abort' or method == 'steer') and not client.active then
    notify('No Indiecode prompt is running')
    return
  end
  client.sequence = client.sequence + 1
  local message = { id = client.sequence, method = method, text = text, target = client.active }
  local encoded = vim.json.encode(message) .. '\n'
  if #encoded > MAX_REQUEST then
    notify('Indiecode request exceeds 1 MiB', vim.log.levels.ERROR)
    return
  end
  if method == 'prompt' then
    client.active, client.streamed = message.id, false
    output(client, '\n')
  end
  if client.ready then
    local ok, err = pcall(client.process.write, client.process, encoded)
    if not ok then
      notify(tostring(err), vim.log.levels.ERROR)
      stop(client)
    end
  else
    client.waiting = encoded
  end
end

function M.setup(opts)
  if vim.fn.has('nvim-0.10') == 0 then error('Indiecode requires Neovim 0.10 or newer') end
  config = vim.tbl_extend('force', config, opts or {})
  api.nvim_create_user_command('IndiecodePrompt', function(args)
    local cwd = vim.fn.getcwd()
    local selection = ''
    if args.range > 0 then
      local path = vim.fn.fnamemodify(api.nvim_buf_get_name(0), ':.')
      local lines = api.nvim_buf_get_lines(0, args.line1 - 1, args.line2, false)
      selection = '\n\nSelection from ' .. path .. '\n\n' .. table.concat(lines, '\n')
    end
    local function prompt(text)
      if not text or not text:find('%S') then return end
      local client = start(cwd)
      if client then
        send(client, 'prompt', text .. selection)
        show(client)
      end
    end
    if args.args ~= '' then prompt(args.args) else vim.ui.input({ prompt = 'Indiecode prompt: ' }, prompt) end
  end, { nargs = '*', range = true, desc = 'Prompt Indiecode, optionally with selected lines' })
  api.nvim_create_user_command('IndiecodeSteer', function(args)
    local client = sessions[vim.fn.getcwd()]
    if client then send(client, 'steer', args.args) else notify('No Indiecode session') end
  end, { nargs = '+', desc = 'Steer the current Indiecode turn' })
  api.nvim_create_user_command('IndiecodeAbort', function()
    local client = sessions[vim.fn.getcwd()]
    if client then send(client, 'abort') else notify('No Indiecode session') end
  end, { desc = 'Abort the current Indiecode turn' })
  api.nvim_create_user_command('IndiecodeStatus', function()
    local client = sessions[vim.fn.getcwd()]
    if client then
      send(client, 'status')
      show(client)
    else
      notify('No Indiecode session')
    end
  end, { desc = 'Show the Indiecode session status' })
  api.nvim_create_user_command('IndiecodeClose', function()
    local client = sessions[vim.fn.getcwd()]
    if client then stop(client) end
  end, { desc = 'Close the current Indiecode session' })
  api.nvim_create_user_command('IndiecodeResume', function(args)
    local cwd = vim.fn.getcwd()
    if sessions[cwd] then
      notify('Close the current Indiecode session before resuming a saved session')
      return
    end
    local client = start(cwd, args.args)
    if client then show(client) end
  end, { nargs = 1, desc = 'Resume an Indiecode session by ID' })
  local group = api.nvim_create_augroup('IndiecodeLocal', { clear = true })
  api.nvim_create_autocmd('VimLeavePre', { group = group, callback = function()
    for _, client in pairs(sessions) do stop(client) end
  end })
end

return M
