--[[
  strim.lua : script OBS (Outils > Scripts > +)

  - Raccourcis : F9 Starting soon, F10 Jeu, F7 Pause, F8 Fin, F6 clip (replay buffer),
    F11 +1 mort, Shift+F11 -1 mort, Ctrl+F11 deux fois en 3 s = remise a zero.
    Modifiables dans OBS > Parametres > Raccourcis clavier.
  - Compteur de morts : un total par jeu, sauvegarde dans data/deaths/<jeu>.txt
  - Son du bureau et micros coupes pendant les scenes Starting soon, Pause et Fin ;
    en sortant, seul ce que le script a lui-meme coupe est reactive.
  - Compte a rebours sur le Starting soon, puis bascule automatique sur la scene de jeu.

  L'etat (jeu courant, noms des scenes, fin du compte a rebours) est transmis par ./strim
  via data/obs_state.txt.
]]

obs = obslua

local ROOT = script_path():gsub("[/\\]obs[/\\]?$", "")
local DATA_DIR = ROOT .. "/data"
local STATE_FILE = DATA_DIR .. "/obs_state.txt"
local ACK_FILE = DATA_DIR .. "/obs_ack.txt"
local MUTED_FILE = DATA_DIR .. "/muted_by_strim.txt"

local HOTKEYS_VERSION = 2 -- a incrementer quand les raccourcis par defaut changent
local HOTKEYS = {
  { id = "strim_scene_starting", desc = "Strim : scène Starting soon", key = "OBS_KEY_F9" },
  { id = "strim_scene_game",     desc = "Strim : scène Jeu",           key = "OBS_KEY_F10" },
  { id = "strim_scene_pause",    desc = "Strim : scène Pause",         key = "OBS_KEY_F7" },
  { id = "strim_scene_end",      desc = "Strim : scène Fin",           key = "OBS_KEY_F8" },
  { id = "strim_clip",           desc = "Strim : sauvegarder un clip", key = "OBS_KEY_F6" },
  { id = "strim_deaths_inc",     desc = "Strim : +1 mort",             key = "OBS_KEY_F11" },
  { id = "strim_deaths_dec",     desc = "Strim : -1 mort",             key = "OBS_KEY_F11", shift = true },
  { id = "strim_deaths_reset",   desc = "Strim : morts à zéro (x2)",   key = "OBS_KEY_F11", control = true },
}
local RESET_WINDOW = 3 -- secondes entre les deux appuis de remise a zero
-- Canaux audio globaux d'OBS : 1-2 = audio du bureau, 3-6 = micros/auxiliaires.
local AUDIO_CHANNELS = { 1, 2, 3, 4, 5, 6 }
local COUNTDOWN_SOURCE = "Compte à rebours"

local source_name = "Compteur de morts"
local text_format = "MORTS : {n}"
local countdown_format = "STARTING IN {t}"
local game = "default"
local scenes = { starting = "Starting soon", game = "Jeu", pause = "Pause", ["end"] = "Fin" }
local countdown_end = 0
local last_state = nil
local count = 0
local hotkey_ids = {}
local reset_armed_at = 0

-- ------------------------------------------------------------------ fichiers

local function read_file(path)
  local f = io.open(path, "r")
  if not f then return nil end
  local content = f:read("*a")
  f:close()
  return content
end

local function write_file(path, content)
  local f = io.open(path, "w")
  if not f then
    obs.script_log(obs.LOG_WARNING, "Ecriture impossible : " .. path .. " (lance ./strim une fois)")
    return false
  end
  f:write(content)
  f:close()
  return true
end

local function deaths_file()
  return DATA_DIR .. "/deaths/" .. game:gsub("[^%w_%-]", "_") .. ".txt"
end

local function set_text(name, text)
  local source = obs.obs_get_source_by_name(name)
  if source == nil then return end
  local settings = obs.obs_data_create()
  obs.obs_data_set_string(settings, "text", text)
  obs.obs_source_update(source, settings)
  obs.obs_data_release(settings)
  obs.obs_source_release(source)
end

-- ------------------------------------------------------------------ scenes

local function program_scene_name()
  local scene = obs.obs_frontend_get_current_scene()
  if scene == nil then return nil end
  local name = obs.obs_source_get_name(scene)
  obs.obs_source_release(scene)
  return name
end

local function switch_scene(name)
  local source = obs.obs_get_source_by_name(name)
  if source == nil then
    obs.script_log(obs.LOG_WARNING, "Scene introuvable : " .. name .. " (lance ./strim)")
    return
  end
  obs.obs_frontend_set_current_scene(source)
  obs.obs_source_release(source)
end

-- ------------------------------------------------------------------ compteur de morts

local function update_deaths_text()
  set_text(source_name, (text_format:gsub("{n}", tostring(count))))
end

local function set_count(value)
  count = math.max(0, value)
  write_file(deaths_file(), tostring(count))
  update_deaths_text()
end

local function load_count()
  count = tonumber(read_file(deaths_file()) or "") or 0
  update_deaths_text()
end

local function on_reset(pressed)
  if not pressed then return end
  local now = os.time()
  if now - reset_armed_at <= RESET_WINDOW then
    reset_armed_at = 0
    set_count(0)
    obs.script_log(obs.LOG_INFO, "Compteur de morts remis a zero (" .. game .. ")")
  else
    reset_armed_at = now
    obs.script_log(obs.LOG_INFO, "Rappuie dans les 3 s pour remettre le compteur a zero")
  end
end

local function on_clip(pressed)
  if not pressed then return end
  if obs.obs_frontend_replay_buffer_active() then
    obs.obs_frontend_replay_buffer_save()
  else
    obs.script_log(obs.LOG_WARNING, "Replay buffer inactif : relance ./strim (ou redemarre OBS)")
  end
end

local function scene_hotkey(key)
  return function(pressed) if pressed then switch_scene(scenes[key]) end end
end

local CALLBACKS = {
  strim_scene_starting = scene_hotkey("starting"),
  strim_scene_game = scene_hotkey("game"),
  strim_scene_pause = scene_hotkey("pause"),
  strim_scene_end = scene_hotkey("end"),
  strim_clip = on_clip,
  strim_deaths_inc = function(pressed) if pressed then set_count(count + 1) end end,
  strim_deaths_dec = function(pressed) if pressed then set_count(count - 1) end end,
  strim_deaths_reset = on_reset,
}

-- ------------------------------------------------------------------ son coupe sur les ecrans

local function is_screen_scene(name)
  return name ~= nil and (name == scenes.starting or name == scenes.pause or name == scenes["end"])
end

local function muted_by_us()
  local names = {}
  for name in (read_file(MUTED_FILE) or ""):gmatch("[^\r\n]+") do names[name] = true end
  return names
end

local function apply_audio_guard()
  local on_screen = is_screen_scene(program_scene_name())
  local ours = muted_by_us()
  for _, channel in ipairs(AUDIO_CHANNELS) do
    local source = obs.obs_get_output_source(channel)
    if source ~= nil then
      local name = obs.obs_source_get_name(source)
      if on_screen and not obs.obs_source_muted(source) then
        obs.obs_source_set_muted(source, true)
        ours[name] = true
      elseif not on_screen and ours[name] then
        obs.obs_source_set_muted(source, false)
        ours[name] = nil
      end
      obs.obs_source_release(source)
    end
  end
  local lines = {}
  for name in pairs(ours) do lines[#lines + 1] = name end
  write_file(MUTED_FILE, table.concat(lines, "\n"))
end

local function on_frontend_event(event)
  if event == obs.OBS_FRONTEND_EVENT_SCENE_CHANGED
      or event == obs.OBS_FRONTEND_EVENT_FINISHED_LOADING
      or event == obs.OBS_FRONTEND_EVENT_STREAMING_STARTING then
    apply_audio_guard()
  end
end

-- ------------------------------------------------------------------ compte a rebours

local function tick_countdown()
  if countdown_end <= 0 then return end
  local remaining = countdown_end - os.time()
  if remaining <= 0 then
    countdown_end = 0
    set_text(COUNTDOWN_SOURCE, "")
    -- On ne bascule que si on est encore sur le Starting soon (pas si tu as deja change de scene).
    if program_scene_name() == scenes.starting then switch_scene(scenes.game) end
    return
  end
  local t = string.format("%02d:%02d", math.floor(remaining / 60), remaining % 60)
  set_text(COUNTDOWN_SOURCE, (countdown_format:gsub("{t}", t)))
end

-- ------------------------------------------------------------------ etat transmis par ./strim

local function poll_state()
  local content = read_file(STATE_FILE)
  if content ~= nil and content ~= last_state then
    last_state = content
    local values = {}
    for line in content:gmatch("[^\r\n]+") do
      local k, v = line:match("^([%w_]+)=(.*)$")
      if k then values[k] = v end
    end
    for _, key in ipairs({ "starting", "game", "pause", "end" }) do
      local v = values[key .. "_scene"]
      if v and v ~= "" then scenes[key] = v end
    end
    if values.game and values.game ~= "" and values.game ~= game then
      game = values.game
      load_count()
    else
      update_deaths_text()
    end
    countdown_end = tonumber(values.countdown_end or "") or 0
    if countdown_end <= os.time() then
      countdown_end = 0
      set_text(COUNTDOWN_SOURCE, "")
    end
    apply_audio_guard()
    if values.nonce then write_file(ACK_FILE, values.nonce) end
  end
  tick_countdown()
end

-- ------------------------------------------------------------------ interface OBS

function script_description()
  return [[<h3>strim</h3>
<p><b>Raccourcis</b> : F9 Starting soon, F10 Jeu, F7 Pause, F8 Fin, F6 clip,
F11 +1 mort, Shift+F11 -1, Ctrl+F11 deux fois = remise à zéro
(modifiables dans Paramètres &gt; Raccourcis clavier).</p>
<p><b>Son coupé</b> (bureau + micros) pendant Starting soon, Pause et Fin.</p>
<p>Jeu, compte à rebours et scènes sont choisis avec <code>./strim</code>.</p>]]
end

function script_properties()
  local props = obs.obs_properties_create()
  obs.obs_properties_add_text(props, "source_name", "Source du compteur", obs.OBS_TEXT_DEFAULT)
  obs.obs_properties_add_text(props, "text_format", "Format ({n} = morts)", obs.OBS_TEXT_DEFAULT)
  obs.obs_properties_add_text(props, "countdown_format", "Compte à rebours ({t} = mm:ss)", obs.OBS_TEXT_DEFAULT)
  obs.obs_properties_add_button(props, "btn_inc", "+1 mort", function() set_count(count + 1) return false end)
  obs.obs_properties_add_button(props, "btn_dec", "-1 mort", function() set_count(count - 1) return false end)
  obs.obs_properties_add_button(props, "btn_reset", "Remettre à zéro", function() set_count(0) return false end)
  return props
end

function script_defaults(settings)
  obs.obs_data_set_default_string(settings, "source_name", "Compteur de morts")
  obs.obs_data_set_default_string(settings, "text_format", "MORTS : {n}")
  obs.obs_data_set_default_string(settings, "countdown_format", "STARTING IN {t}")
end

function script_update(settings)
  source_name = obs.obs_data_get_string(settings, "source_name")
  text_format = obs.obs_data_get_string(settings, "text_format")
  countdown_format = obs.obs_data_get_string(settings, "countdown_format")
  update_deaths_text()
end

local function default_binding(hk)
  local array = obs.obs_data_array_create()
  local binding = obs.obs_data_create()
  obs.obs_data_set_string(binding, "key", hk.key)
  if hk.shift then obs.obs_data_set_bool(binding, "shift", true) end
  if hk.control then obs.obs_data_set_bool(binding, "control", true) end
  obs.obs_data_array_push_back(array, binding)
  obs.obs_data_release(binding)
  return array
end

function script_load(settings)
  -- Raccourcis par defaut au premier chargement ou quand ils changent ; sinon ceux de l'utilisateur.
  local use_defaults = obs.obs_data_get_int(settings, "hotkeys_version") < HOTKEYS_VERSION
  for _, hk in ipairs(HOTKEYS) do
    local id = obs.obs_hotkey_register_frontend(hk.id, hk.desc, CALLBACKS[hk.id])
    hotkey_ids[hk.id] = id
    local array = use_defaults and default_binding(hk) or obs.obs_data_get_array(settings, hk.id)
    obs.obs_hotkey_load(id, array)
    obs.obs_data_array_release(array)
  end
  obs.obs_data_set_int(settings, "hotkeys_version", HOTKEYS_VERSION)

  source_name = obs.obs_data_get_string(settings, "source_name")
  text_format = obs.obs_data_get_string(settings, "text_format")
  countdown_format = obs.obs_data_get_string(settings, "countdown_format")
  load_count()
  poll_state()
  obs.obs_frontend_add_event_callback(on_frontend_event)
  obs.timer_add(poll_state, 500)
end

function script_save(settings)
  for _, hk in ipairs(HOTKEYS) do
    local array = obs.obs_hotkey_save(hotkey_ids[hk.id])
    obs.obs_data_set_array(settings, hk.id, array)
    obs.obs_data_array_release(array)
  end
end

function script_unload()
  obs.timer_remove(poll_state)
end
