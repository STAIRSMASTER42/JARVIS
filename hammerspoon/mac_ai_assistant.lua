-- System-wide screenshot assistant. Hammerspoon owns the hotkey and popup.
-- Python owns the OpenAI request. The API key never enters this process.

local M = {}

local log = hs.logger.new("mac-ai-assistant", "info")
local HOME = os.getenv("HOME") or ""
local CONFIG_PATH = HOME .. "/.config/mac-ai-assistant/config.json"
local INSTALL_PATH = HOME .. "/.config/mac-ai-assistant/install.json"

local DEFAULTS = {
  shortcut = { modifiers = { "ctrl", "alt" }, key = "]" },
  popup = { width = 400, max_height = 520, margin = 16 },
}

local decodeResult
local checkInjection
local startInjectionTimer

local state = {
  session = 0,
  busy = false,
  started = false,
  responseId = nil,
  config = nil,
  root = nil,
  hotkey = nil,
  ocrHotkey = nil,
  enabled = true,
  menubar = nil,
  webview = nil,
  userContent = nil,
  task = nil,
  captureTimer = nil,
  ocrTask = nil,
  imagePath = nil,
  pageReady = false,
  pendingJS = {},
  popupFrame = nil,
  model = "fast",
  chatId = nil,
  messages = {},
  human = false,
  turns = 0,
  injectionTask = nil,
  injectionTimer = nil,
  lastInjectionWhere = nil,
}

local function shellQuote(value)
  return "'" .. tostring(value):gsub("'", "'\\''") .. "'"
end

local function readFile(path)
  local handle = io.open(path, "r")
  if not handle then
    return nil
  end
  local contents = handle:read("*a")
  handle:close()
  return contents
end

local function writeFile(path, contents)
  local handle = io.open(path, "w")
  if not handle then
    return false
  end
  handle:write(contents)
  handle:close()
  return true
end

local function realpath(path)
  local command = "/usr/bin/python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' " .. shellQuote(path)
  local output, ok = hs.execute(command)
  if not ok or not output then
    return path
  end
  return (output:gsub("%s+$", ""))
end

local function moduleDirectory()
  local source = debug.getinfo(1, "S").source or ""
  if source:sub(1, 1) == "@" then
    source = source:sub(2)
  end
  local resolved = realpath(source)
  return resolved:match("^(.*)/[^/]+$") or "."
end

local function loadJSON(path)
  local raw = readFile(path)
  if not raw or raw == "" then
    return nil
  end
  local ok, decoded = pcall(hs.json.decode, raw)
  if ok and type(decoded) == "table" then
    return decoded
  end
  return nil, "invalid"
end

local function loadConfig()
  local config = {
    shortcut = {
      modifiers = { "ctrl", "alt" },
      key = "]",
    },
    popup = {
      width = DEFAULTS.popup.width,
      max_height = DEFAULTS.popup.max_height,
      margin = DEFAULTS.popup.margin,
    },
  }
  local decoded, status = loadJSON(CONFIG_PATH)
  if status == "invalid" then
    hs.notify.show("Screen Assistant", "", "The config file is invalid JSON. Using the default shortcut.")
  elseif type(decoded) == "table" then
    if type(decoded.shortcut) == "table" then
      if type(decoded.shortcut.modifiers) == "table" and #decoded.shortcut.modifiers > 0 then
        config.shortcut.modifiers = decoded.shortcut.modifiers
      end
      if type(decoded.shortcut.key) == "string" and decoded.shortcut.key ~= "" then
        config.shortcut.key = decoded.shortcut.key
      end
    end
    if type(decoded.popup) == "table" then
      for _, field in ipairs({ "width", "max_height", "margin" }) do
        if type(decoded.popup[field]) == "number" then
          config.popup[field] = decoded.popup[field]
        end
      end
    end
  end
  state.config = config
end

local function findRoot()
  local install = loadJSON(INSTALL_PATH)
  if type(install) == "table" and type(install.project_root) == "string" then
    if hs.fs.attributes(install.project_root .. "/scripts/run.sh") then
      state.root = install.project_root
      return
    end
  end
  local parent = moduleDirectory():match("^(.*)/hammerspoon$")
  if parent and hs.fs.attributes(parent .. "/scripts/run.sh") then
    state.root = parent
    return
  end
  state.root = nil
end

local function redact(value)
  local text = tostring(value or "")
  text = text:gsub("sk%-[%w_%-]+", "[redacted]")
  text = text:gsub("Bearer%s+[%w%._%-]+", "Bearer [redacted]")
  return text
end

local function deleteFile(path)
  if path and path ~= "" then
    os.remove(path)
  end
end

local function stopWatchdog()
  if state.watchdog then
    state.watchdog:stop()
    state.watchdog = nil
  end
end

local function cancelWork()
  state.session = (state.session or 0) + 1
  state.busy = false
  state.responseId = nil
  stopWatchdog()
  if state.captureTimer then
    state.captureTimer:stop()
    state.captureTimer = nil
  end
  local imagePath = state.imagePath
  state.imagePath = nil
  state.pendingImage = nil
  local task = state.task
  state.task = nil
  _G.macAIAssistantTask = nil
  if task then
    pcall(function() task:terminate() end)
  end
  local injectionTask = state.injectionTask
  state.injectionTask = nil
  if injectionTask then
    pcall(function() injectionTask:terminate() end)
  end
  if state.injectionTimer then
    state.injectionTimer:stop()
    state.injectionTimer = nil
  end
  deleteFile(imagePath)
end

local function scriptFor(fn, value)
  if value == nil then
    return "window.assistant && window.assistant." .. fn .. "()"
  end
  if type(value) == "boolean" then
    return "window.assistant && window.assistant." .. fn .. "(" .. (value and "true" or "false") .. ")"
  end
  local encoded = hs.base64.encode(tostring(value))
  if not encoded then
    return nil
  end
  encoded = encoded:gsub("%s", "")
  return "window.assistant && window.assistant." .. fn .. "(window.assistant.decodeB64('" .. encoded .. "'))"
end

local function flushJS()
  local pending = state.pendingJS or {}
  state.pendingJS = {}
  for _, item in ipairs(pending) do
    local script = scriptFor(item[1], item[2])
    local view = state.webview
    if script and view then
      pcall(function()
        view:evaluateJavaScript(script)
      end)
    end
  end
end

local function callJS(fn, value)
  if not state.webview then
    return
  end
  if not state.pageReady then
    state.pendingJS[#state.pendingJS + 1] = { fn, value }
    return
  end
  state.pendingJS = { { fn, value } }
  flushJS()
end

local function popupRect(screen, width, height)
  local popup = (state.config and state.config.popup) or DEFAULTS.popup
  local frame = screen:frame()
  local margin = popup.margin
  local maxWidth = math.max(160, frame.w - (margin * 2))
  local maxHeight = math.max(160, frame.h - (margin * 2))
  width = width or popup.width
  if not height then
    height = math.min(popup.max_height, frame.h - (margin * 2))
    if height < 220 then
      height = math.min(220, frame.h)
    end
  end
  if width > maxWidth then
    width = maxWidth
  end
  if height > maxHeight then
    height = maxHeight
  end
  return {
    x = frame.x + frame.w - width - margin,
    y = frame.y + margin,
    w = width,
    h = height,
  }
end

local function rememberFrame(view)
  if not view then
    return
  end
  local ok, frame = pcall(function()
    return view:frame()
  end)
  if ok and type(frame) == "table" and frame.w and frame.h and frame.w > 0 and frame.h > 0 then
    state.popupFrame = frame
  end
end

local function chatHasUserMessage()
  for _, message in ipairs(state.messages or {}) do
    if type(message) == "table" and message.role == "user" and tostring(message.text or "") ~= "" then
      return true
    end
  end
  return false
end

local function rememberMessage(role, text)
  text = tostring(text or "")
  if text == "" then
    return
  end
  state.messages = state.messages or {}
  state.messages[#state.messages + 1] = { role = role, text = text }
end

local function clearChatState()
  state.chatId = nil
  state.messages = {}
  state.responseId = nil
  state.human = false
  state.turns = 0
  state.lastInjectionWhere = nil
end

local function runChats(args)
  if not state.root then
    return nil, "The assistant is not installed. Run scripts/install.sh."
  end
  local script = state.root .. "/scripts/run.sh"
  if not hs.fs.attributes(script) then
    return nil, "scripts/run.sh is missing. Re-run scripts/install.sh."
  end
  local command = shellQuote(script) .. " chats --config " .. shellQuote(CONFIG_PATH)
  for _, arg in ipairs(args) do
    command = command .. " " .. shellQuote(arg)
  end
  local output = hs.execute(command)
  local payload = decodeResult(output)
  if not payload then
    return nil, "Saved chats could not be read."
  end
  if not payload.ok then
    return nil, payload.error or "Saved chats could not be read."
  end
  return payload
end

local function saveCurrentChat()
  if not chatHasUserMessage() then
    return
  end
  local path = os.tmpname()
  local encoded = hs.json.encode({
    id = state.chatId or "",
    model = state.model or "",
    response_id = state.responseId or "",
    human = state.human == true,
    messages = state.messages or {},
  })
  if not encoded or not writeFile(path, encoded) then
    os.remove(path)
    return
  end
  local result = runChats({ "save", "--file", path })
  os.remove(path)
  if result and type(result.chat) == "table" and result.chat.id then
    state.chatId = result.chat.id
  end
end

checkInjection = function()
  if not chatHasUserMessage() or state.injectionTask then
    return
  end
  if not state.root then
    return
  end
  local script = state.root .. "/scripts/run.sh"
  if not hs.fs.attributes(script) then
    return
  end
  local path = os.tmpname()
  local encoded = hs.json.encode({ messages = state.messages or {} })
  if not encoded or not writeFile(path, encoded) then
    os.remove(path)
    return
  end
  local command = {
    script,
    "injection",
    "check",
    "--file",
    path,
    "--config",
    CONFIG_PATH,
  }
  local task = hs.task.new("/bin/bash", function(_, stdOut, _)
    state.injectionTask = nil
    os.remove(path)
    if not state.webview then
      return
    end
    local payload = decodeResult(stdOut)
    if not payload or not payload.ok or not payload.injection then
      return
    end
    local where = tostring(payload.where or "this chat")
    if where == state.lastInjectionWhere then
      return
    end
    state.lastInjectionWhere = where
    callJS("showInjection", "CHAT3 found a prompt injection in " .. where .. ".")
  end, command)
  if not task then
    os.remove(path)
    return
  end
  task:setWorkingDirectory(state.root)
  state.injectionTask = task
  if not task:start() then
    state.injectionTask = nil
    os.remove(path)
  end
end

startInjectionTimer = function()
  if state.injectionTimer then
    return
  end
  state.injectionTimer = hs.timer.doEvery(180, function()
    if state.webview then
      checkInjection()
    end
  end)
end

local function closePopup()
  local view = state.webview
  rememberFrame(view)
  saveCurrentChat()
  state.webview = nil
  state.userContent = nil
  state.pageReady = false
  state.pendingJS = {}
  cancelWork()
  clearChatState()
  if view then
    pcall(function() view:delete() end)
  end
end

local function allowedModel(value)
  local allowed = {
    ["gpt-6-astra"] = true,
    ["gpt-6.1-sol"] = true,
    ["gpt-6-luna"] = true,
    ["fast"] = true,
  }
  if type(value) == "string" and allowed[value] then
    return value
  end
  if type(state.model) == "string" and allowed[state.model] then
    return state.model
  end
  return "fast"
end

local function appendModel(args, value)
  table.insert(args, "--model")
  table.insert(args, allowedModel(value))
end

local function onWebMessage(message)
  local body = message
  if type(message) == "table" and type(message.body) == "table" then
    body = message.body
  end
  if type(body) ~= "table" then
    return
  end
  if body.action == "close" then
    closePopup()
  elseif body.action == "copy" then
    hs.pasteboard.setContents(tostring(body.text or ""))
    callJS("flash", "Copied.")
  elseif body.action == "followup" then
    M.followup(tostring(body.text or ""), body.model, body.human == true)
  elseif body.action == "again" then
    M.captureAgain(tostring(body.text or ""), body.model, body.human == true)
  elseif body.action == "library" then
    M.openLibrary()
  elseif body.action == "ocr" then
    M.copyText()
  elseif body.action == "human" then
    state.human = body.human == true
  elseif body.action == "chats" then
    M.showChats()
  elseif body.action == "load-chat" then
    M.loadChat(tostring(body.id or ""))
  elseif body.action == "new-chat" then
    M.newChat()
  elseif body.action == "model" then
    local nextModel = allowedModel(body.model)
    if nextModel ~= state.model then
      state.model = nextModel
      state.responseId = nil
      saveCurrentChat()
    end
  end
end

local function readBinary(path)
  local handle = io.open(path, "rb")
  if not handle then
    return nil
  end
  local contents = handle:read("*a")
  handle:close()
  return contents
end

-- WKWebView's loadHTMLString does not load file: subresources, so KaTeX
-- and its fonts are inlined. The popup still works with no network.
local function inlineMathAssets(html, dir)
  local css = readFile(dir .. "/vendor/katex/katex.min.css")
  local js = readFile(dir .. "/vendor/katex/katex.min.js")
  local render = readFile(dir .. "/render.js")
  if not css or not js or not render then
    return nil
  end
  css = css:gsub(',url%(fonts/[^%)]+%.woff%) format%("woff"%)', "")
  css = css:gsub(',url%(fonts/[^%)]+%.ttf%) format%("truetype"%)', "")
  css = css:gsub("url%(fonts/([^%)]+)%)", function(name)
    if name:find("/", 1, true) or name:find("..", 1, true) then
      return "url(fonts/" .. name .. ")"
    end
    local font = readBinary(dir .. "/vendor/katex/fonts/" .. name)
    if not font or font == "" then
      log.w("missing math font " .. name)
      return "url(fonts/" .. name .. ")"
    end
    return 'url("data:font/woff2;base64,' .. hs.base64.encode(font) .. '")'
  end)
  html = html:gsub('<link rel="stylesheet" href="vendor/katex/katex.min.css">', function()
    return "<style>" .. css .. "</style>"
  end, 1)
  html = html:gsub('<script src="vendor/katex/katex.min.js"></script>', function()
    return "<script>" .. js .. "</script>"
  end, 1)
  html = html:gsub('<script src="render.js"></script>', function()
    return "<script>" .. render .. "</script>"
  end, 1)
  return html
end

local function popupHTML()
  local dir = moduleDirectory()
  local html = readFile(dir .. "/popup.html")
  if not html then
    return nil
  end
  local ok, bundled = pcall(inlineMathAssets, html, dir)
  if ok and type(bundled) == "string" and bundled ~= "" then
    return bundled
  end
  log.e("math assets were not inlined: " .. redact(bundled))
  return html
end

local function ensurePopup(screen)
  if state.webview then
    state.webview:show()
    state.webview:bringToFront(false)
    callJS("setModel", state.model or "fast")
    return
  end

  local html = popupHTML()
  if not html then
    hs.notify.show("Screen Assistant", "", "The popup interface file is missing.")
    return
  end

  local userContent = hs.webview.usercontent.new("macAI")
  userContent:setCallback(function(message)
    local ok, err = pcall(onWebMessage, message)
    if not ok then
      log.e("popup message failed: " .. redact(err))
    end
  end)

  local saved = state.popupFrame
  local rect = popupRect(screen, saved and saved.w, saved and saved.h)
  local view = hs.webview.new(rect, { developerExtrasEnabled = false }, userContent)
  view:windowStyle({ "titled", "closable", "resizable", "utility", "nonactivating" })
  view:windowTitle("Jarvis")
  view:titleVisibility("visible")
  view:level(hs.drawing.windowLevels.floating)
  pcall(function()
    view:behaviorAsLabels({ "canJoinAllSpaces", "stationary", "ignoresCycle" })
  end)
  view:allowTextEntry(true)
  view:closeOnEscape(true)
  view:shadow(true)
  view:deleteOnClose(true)
  if hs.host.interfaceStyle then
    view:darkMode(hs.host.interfaceStyle() == "Dark")
  end
  view:windowCallback(function(action, _, details)
    if action == "frameChange" and type(details) == "table" and details.w and details.h then
      state.popupFrame = details
    end
    if action == "closing" and state.webview == view then
      rememberFrame(view)
      saveCurrentChat()
      state.webview = nil
      state.userContent = nil
      state.pageReady = false
      state.pendingJS = {}
      cancelWork()
      clearChatState()
    end
  end)
  view:policyCallback(function(kind, _, details)
    if kind == "navigationAction" and details and details.navigationType == "linkActivated" then
      local url = details.request and details.request.URL
      if type(url) == "string" and url ~= "" then
        hs.urlevent.openURL(url)
      end
      return false
    end
    if kind == "newWindow" then
      return false
    end
    return true
  end)
  view:navigationCallback(function(action)
    if action == "didFinishNavigation" and state.webview == view then
      state.pageReady = true
      flushJS()
    end
  end)

  state.userContent = userContent
  state.webview = view
  state.pageReady = false
  state.pendingJS = {}
  state.model = "fast"
  view:html(html)
  callJS("setModel", "fast")
  startInjectionTimer()
  view:show()
  view:bringToFront(false)

  hs.timer.doAfter(0.4, function()
    if state.webview == view and not state.pageReady then
      state.pageReady = true
      flushJS()
    end
  end)
end

local function presentLoading(screen)
  ensurePopup(screen)
  callJS("reset")
end

local function presentError(screen, message)
  state.busy = false
  rememberMessage("error", redact(message))
  ensurePopup(screen or hs.mouse.getCurrentScreen() or hs.screen.mainScreen())
  callJS("showError", redact(message))
  saveCurrentChat()
end

decodeResult = function(stdout)
  if type(stdout) ~= "string" then
    return nil
  end
  local trimmed = stdout:match("^%s*(.-)%s*$")
  if not trimmed or trimmed == "" then
    return nil
  end
  local ok, decoded = pcall(hs.json.decode, trimmed)
  if ok and type(decoded) == "table" then
    return decoded
  end
  local last = trimmed:match("([^\n]+)%s*$")
  if last then
    ok, decoded = pcall(hs.json.decode, last)
    if ok and type(decoded) == "table" then
      return decoded
    end
  end
  return nil
end

local function applyResult(session, stdOut, stdErr)
  deleteFile(state.pendingImage)
  state.pendingImage = nil
  stopWatchdog()
  state.task = nil
  _G.macAIAssistantTask = nil
  state.busy = false

  if session ~= state.session or not state.webview then
    return
  end

  local payload = decodeResult(stdOut)
  if not payload then
    local detail = redact(stdErr)
    if detail == "" then
      detail = redact(stdOut)
    end
    if #detail > 240 then
      detail = detail:sub(1, 240)
    end
    if detail == "" then
      detail = "The assistant closed without a result."
    end
    rememberMessage("error", "The assistant returned an unexpected response. " .. detail)
    callJS("showError", "The assistant returned an unexpected response. " .. detail)
    saveCurrentChat()
    return
  end
  if payload.ok then
    state.responseId = payload.response_id or ""
    rememberMessage("assistant", tostring(payload.text or ""))
    callJS("showAnswer", tostring(payload.text or ""))
    saveCurrentChat()
    state.turns = (state.turns or 0) + 1
    if state.turns % 3 == 0 then
      checkInjection()
    end
    log.i("request finished")
  else
    log.i("request failed: " .. tostring(payload.code))
    rememberMessage("error", redact(payload.error or "The request failed."))
    callJS("showError", redact(payload.error or "The request failed."))
    saveCurrentChat()
  end
end

local function runPython(session, args, imagePath)
  if not state.root then
    deleteFile(imagePath)
    presentError(state.screen, "The assistant is not installed. Run scripts/install.sh.")
    return
  end
  local script = state.root .. "/scripts/run.sh"
  if not hs.fs.attributes(script) then
    deleteFile(imagePath)
    presentError(state.screen, "scripts/run.sh is missing. Re-run scripts/install.sh.")
    return
  end
  local command = { script }
  for _, arg in ipairs(args) do
    command[#command + 1] = tostring(arg)
  end

  state.pendingImage = imagePath
  local task = hs.task.new("/bin/bash", function(_, stdOut, stdErr)
    local ok, err = pcall(applyResult, session, stdOut, stdErr)
    if not ok then
      state.busy = false
      state.task = nil
      _G.macAIAssistantTask = nil
      stopWatchdog()
      log.e("result failed: " .. redact(err))
      callJS("showError", "The answer could not be shown. Try the shortcut again.")
    end
    return false
  end, command)

  if not task then
    deleteFile(imagePath)
    presentError(state.screen, "Could not start the OpenAI request.")
    return
  end
  task:setWorkingDirectory(state.root)
  state.task = task
  _G.macAIAssistantTask = task
  if not task:start() then
    state.task = nil
    _G.macAIAssistantTask = nil
    deleteFile(imagePath)
    presentError(state.screen, "Could not start the OpenAI request.")
    return
  end

  stopWatchdog()
  -- Reading articles and drafting can take several model rounds. 180 seconds
  -- stopped those requests, and the killed process then printed a PDF warning.
  state.watchdog = hs.timer.doAfter(600, function()
    state.watchdog = nil
    if session ~= state.session or not state.busy then
      return
    end
    state.session = state.session + 1
    if state.task then
      pcall(function() state.task:terminate() end)
    end
    state.busy = false
    state.task = nil
    _G.macAIAssistantTask = nil
    deleteFile(imagePath)
    callJS("showError", "The request took too long and was stopped. Try again, or ask for one part at a time.")
  end)
end

local function temporaryPNG()
  local directory = hs.fs.temporaryDirectory() or "/tmp/"
  if directory:sub(-1) ~= "/" then
    directory = directory .. "/"
  end
  return directory .. "mac-ai-assistant-" .. tostring(os.time()) .. "-" .. tostring(math.random(100000, 999999)) .. ".png"
end

local function captureScreen(screen)
  local image = screen:snapshot()
  if not image then
    return nil, "Could not capture the screen. Enable Screen Recording for Hammerspoon in System Settings → Privacy & Security → Screen Recording, then quit and reopen Hammerspoon."
  end
  local size = image:size()
  if not size or not size.w or size.w < 2 or not size.h or size.h < 2 then
    return nil, "The screenshot was empty. Enable Screen Recording for Hammerspoon, then quit and reopen Hammerspoon."
  end
  local path = temporaryPNG()
  local saved = image:saveToFile(path)
  local attributes = hs.fs.attributes(path)
  if saved == false or not attributes or not attributes.size or attributes.size < 32 then
    deleteFile(path)
    return nil, "Could not save the screenshot. Enable Screen Recording for Hammerspoon, then quit and reopen Hammerspoon."
  end
  return path
end

local function libraryHealthy()
  local output, ok = hs.execute("/usr/bin/curl -fsS --max-time 1 http://127.0.0.1:8766/health")
  return ok and type(output) == "string" and output:find("jarvis-classes", 1, true) ~= nil
end

function M.openLibrary()
  if not state.root then
    hs.notify.show("Jarvis", "", "The assistant is not installed. Run scripts/install.sh.")
    return
  end
  local function openPage()
    hs.urlevent.openURL("http://127.0.0.1:8766/")
  end
  if libraryHealthy() then
    openPage()
    return
  end
  local running = false
  if state.libraryTask then
    local ok, active = pcall(function() return state.libraryTask:isRunning() end)
    running = ok and active
  end
  if not running then
    local script = state.root .. "/scripts/run.sh"
    local task = hs.task.new("/bin/bash", function()
      return false
    end, { script, "classes", "serve" })
    if not task then
      hs.notify.show("Jarvis", "", "The classes window could not open.")
      return
    end
    task:setWorkingDirectory(state.root)
    state.libraryTask = task
    _G.macAILibraryTask = task
    if not task:start() then
      state.libraryTask = nil
      _G.macAILibraryTask = nil
      hs.notify.show("Jarvis", "", "The classes window could not open.")
      return
    end
  end
  local attempts = 0
  local function poll()
    attempts = attempts + 1
    if libraryHealthy() then
      openPage()
      return
    end
    if attempts < 10 then
      hs.timer.doAfter(0.25, poll)
    else
      hs.notify.show("Jarvis", "", "The classes window could not open.")
    end
  end
  poll()
end

function M.copyText()
  if state.busy then
    callJS("flash", "A request is already running.")
    return
  end
  if not state.root then
    hs.notify.show("Jarvis", "", "The assistant is not installed. Run scripts/install.sh.")
    return
  end
  state.busy = true
  state.session = state.session + 1
  local session = state.session
  local path = temporaryPNG()
  local screen = hs.mouse.getCurrentScreen() or hs.screen.mainScreen()
  local wasVisible = state.webview and state.webview:isVisible()
  if wasVisible then
    state.webview:hide()
  end

  local function finish(message)
    if session ~= state.session then
      return
    end
    state.busy = false
    if wasVisible then
      ensurePopup(screen)
      callJS("flash", message)
    elseif message ~= "" then
      hs.notify.show("Jarvis", "", message)
    end
  end

  local task = hs.task.new("/usr/sbin/screencapture", function(exitCode)
    state.ocrTask = nil
    if session ~= state.session then
      deleteFile(path)
      return false
    end
    local attributes = hs.fs.attributes(path)
    if exitCode ~= 0 or not attributes or not attributes.size or attributes.size < 32 then
      deleteFile(path)
      finish("Canceled.")
      return false
    end
    local script = state.root .. "/scripts/run.sh"
    local reader = hs.task.new("/bin/bash", function(_, stdOut, stdErr)
      state.ocrTask = nil
      if session ~= state.session then
        deleteFile(path)
        return false
      end
      local payload = decodeResult(stdOut)
      if not payload then
        deleteFile(path)
        finish("The text could not be read.")
        return false
      end
      if not payload.ok then
        finish(redact(payload.error or "The text could not be read."))
        return false
      end
      local text = tostring(payload.text or "")
      if text == "" then
        finish("No text found.")
        return false
      end
      hs.pasteboard.setContents(text)
      finish("Text copied.")
      return false
    end, { script, "ocr", "--image", path })
    if not reader then
      deleteFile(path)
      finish("The text could not be read.")
      return false
    end
    reader:setWorkingDirectory(state.root)
    state.ocrTask = reader
    if not reader:start() then
      state.ocrTask = nil
      deleteFile(path)
      finish("The text could not be read.")
    end
    return false
  end, { "-i", path })
  state.ocrTask = task
  if not task or not task:start() then
    state.ocrTask = nil
    deleteFile(path)
    finish("The screen selection could not open.")
  end
end

function M.captureAgain(note, model, human)
  if state.busy then
    callJS("flash", "A request is already running.")
    return
  end
  note = (note or ""):gsub("^%s+", ""):gsub("%s+$", "")

  callJS("clearQuestion")
  state.busy = true
  state.session = state.session + 1
  local session = state.session
  local previousId = state.responseId
  if not previousId or previousId == "" then
    previousId = nil
  end
  state.screen = hs.mouse.getCurrentScreen() or hs.screen.mainScreen()
  callJS("setBusy", true)

  local function capture()
    if session ~= state.session then
      return
    end
    local path, err = captureScreen(state.screen)
    if not path then
      presentError(state.screen, err)
      return
    end
    state.imagePath = path
    local label = previousId and "Another screenshot" or "Screenshot"
    if note ~= "" then
      label = label .. "\n\n" .. note
    end
    state.human = human == true
    rememberMessage("user", label)
    local args = {
      "analyze",
      "--image",
      path,
      "--config",
      CONFIG_PATH,
    }
    if previousId then
      table.insert(args, "--previous-id")
      table.insert(args, previousId)
    end
    if note ~= "" then
      table.insert(args, "--text")
      table.insert(args, note)
    end
    appendModel(args, model)
    if human then
      table.insert(args, "--human")
    end
    local shown, showErr = pcall(function()
      if previousId then
        ensurePopup(state.screen)
      else
        presentLoading(state.screen)
      end
      callJS("addUser", label)
      runPython(session, args, path)
    end)
    if not shown then
      state.busy = false
      deleteFile(path)
      log.e("popup failed: " .. redact(showErr))
      hs.notify.show("Screen Assistant", "", "The popup could not open. " .. redact(showErr))
    end
  end

  if state.webview and state.webview:isVisible() then
    state.webview:hide()
    state.captureTimer = hs.timer.doAfter(0.15, function()
      state.captureTimer = nil
      capture()
    end)
  else
    capture()
  end
end

function M.followup(text, model, human)
  text = (text or ""):gsub("^%s+", ""):gsub("%s+$", "")
  if text == "" then
    return
  end
  if state.busy then
    callJS("flash", "A request is already running.")
    return
  end
  state.busy = true
  state.session = state.session + 1
  local session = state.session
  state.human = human == true
  rememberMessage("user", text)
  callJS("addUser", text)
  local args = {
    "followup",
    "--text",
    text,
    "--config",
    CONFIG_PATH,
  }
  appendModel(args, model)
  if human then
    table.insert(args, "--human")
  end
  if state.responseId and state.responseId ~= "" then
    table.insert(args, "--previous-id")
    table.insert(args, state.responseId)
  end
  runPython(session, args)
end

function M.showChats()
  if state.busy then
    callJS("flash", "A request is already running.")
    return
  end
  saveCurrentChat()
  local payload, err = runChats({ "list" })
  if not payload then
    callJS("flash", err or "Saved chats could not be listed.")
    return
  end
  callJS("showChats", hs.json.encode({ chats = payload.chats or {} }) or '{"chats":[]}')
end

function M.loadChat(chatId)
  if state.busy then
    callJS("flash", "A request is already running.")
    return
  end
  chatId = tostring(chatId or "")
  if chatId == "" then
    return
  end
  saveCurrentChat()
  local payload, err = runChats({ "load", "--id", chatId })
  if not payload or type(payload.chat) ~= "table" then
    callJS("flash", err or "That chat could not be loaded.")
    return
  end
  local chat = payload.chat
  state.chatId = chat.id
  state.messages = type(chat.messages) == "table" and chat.messages or {}
  state.responseId = chat.response_id or ""
  state.model = allowedModel(chat.model)
  state.human = chat.human == true
  state.turns = 0
  state.lastInjectionWhere = nil
  callJS("restoreChat", hs.json.encode(chat) or "{}")
end

function M.newChat()
  if state.busy then
    callJS("flash", "A request is already running.")
    return
  end
  saveCurrentChat()
  clearChatState()
  callJS("clearChat")
  callJS("setModel", state.model or "fast")
end

function M.show(force)
  if not state.enabled and not force then
    return
  end
  if state.busy then
    if state.webview and state.webview:isVisible() then
      state.webview:bringToFront(false)
    end
    return
  end
  state.screen = hs.mouse.getCurrentScreen() or hs.screen.mainScreen()
  ensurePopup(state.screen)
end

local function shortcutLabel()
  local shortcut = (state.config and state.config.shortcut) or DEFAULTS.shortcut
  local symbols = { ctrl = "⌃", alt = "⌥", shift = "⇧", cmd = "⌘" }
  local label = ""
  for _, modifier in ipairs(shortcut.modifiers or {}) do
    label = label .. (symbols[modifier] or modifier)
  end
  return label .. tostring(shortcut.key or "]")
end

local function bindHotkey()
  if state.hotkey then
    state.hotkey:delete()
    state.hotkey = nil
  end
  local shortcut = state.config.shortcut
  local ok, hotkeyOrErr = pcall(function()
    return hs.hotkey.bind(shortcut.modifiers, shortcut.key, function()
      M.show()
    end)
  end)
  if not ok or not hotkeyOrErr then
    log.e("hotkey failed: " .. redact(hotkeyOrErr))
    hs.notify.show(
      "Screen Assistant",
      "",
      "Could not bind " .. shortcutLabel() .. ". Check shortcut.modifiers and shortcut.key in the config file."
    )
    return
  end
  state.hotkey = hotkeyOrErr
  if not state.enabled then
    state.hotkey:disable()
  end
  if state.ocrHotkey then
    state.ocrHotkey:delete()
    state.ocrHotkey = nil
  end
  local ocrOk, ocrHotkey = pcall(function()
    return hs.hotkey.bind({ "ctrl", "alt" }, "c", function()
      M.copyText()
    end)
  end)
  if ocrOk and ocrHotkey then
    state.ocrHotkey = ocrHotkey
    if not state.enabled then
      state.ocrHotkey:disable()
    end
  end
end

local function menuItems()
  local enabledTitle = state.enabled and "Disable shortcut" or "Enable shortcut"
  return {
    {
      title = "Copy text  ⌃⌥C",
      fn = function()
        M.copyText()
      end,
    },
    {
      title = "Open Jarvis  " .. shortcutLabel(),
      fn = function()
        M.show(true)
      end,
    },
    {
      title = enabledTitle,
      fn = function()
        state.enabled = not state.enabled
        if state.hotkey then
          if state.enabled then
            state.hotkey:enable()
          else
            state.hotkey:disable()
          end
        end
        if state.ocrHotkey then
          if state.enabled then
            state.ocrHotkey:enable()
          else
            state.ocrHotkey:disable()
          end
        end
      end,
    },
    {
      title = "Reload config",
      fn = function()
        loadConfig()
        bindHotkey()
      end,
    },
    { title = "-" },
    {
      title = "Quit Screen Assistant",
      fn = function()
        M.stop()
      end,
    },
  }
end

local function warnAccessibility()
  if hs.accessibilityState and hs.accessibilityState(false) == false then
    hs.notify.show(
      "Screen Assistant",
      "",
      "Turn on Accessibility for Hammerspoon so the keyboard shortcut works in every app."
    )
  end
end

function M.start()
  M.stop()
  state.enabled = true
  loadConfig()
  findRoot()
  bindHotkey()
  state.menubar = hs.menubar.new()
  if state.menubar then
    state.menubar:setTitle("AI")
    state.menubar:setTooltip("Screen Assistant")
    state.menubar:setMenu(function()
      return menuItems()
    end)
  end
  state.started = true
  _G.macAIAssistantStop = M.stop
  warnAccessibility()
  log.i("Screen Assistant started (" .. shortcutLabel() .. ")")
end

function M.stop()
  closePopup()
  if state.hotkey then
    state.hotkey:delete()
    state.hotkey = nil
  end
  if state.ocrHotkey then
    state.ocrHotkey:delete()
    state.ocrHotkey = nil
  end
  if state.menubar then
    state.menubar:delete()
    state.menubar = nil
  end
  state.started = false
  state.enabled = false
end

return M
