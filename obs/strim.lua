--[[
  strim.lua : script OBS (Outils > Scripts > +)

  Raccourcis (modifiables dans OBS > Parametres > Raccourcis clavier) :
    F10            Jeu <-> Starting soon
    Shift+F10      lance le stream ; deux fois en 3 s pour le couper (pas de coupure par accident)
    F6             clip (replay buffer)
    F8             clip Twitch (en live ; la touche reste aussi utilisable par Medal)
    F12            webcam (et son cadre) affichee / masquee sur la scene Jeu
    F9             musique dans ton casque : coupee / remise (elle continue sur le stream)
    Morts : comptees automatiquement (service.py) ; +1 / -1 / remise a zero existent sans touche
    par defaut, a attribuer dans les Raccourcis clavier si besoin.

  - Compteur de morts : un total par jeu, sauvegarde dans data/deaths/<jeu>.txt
  - Son du bureau et micros coupes pendant le Starting soon ; en sortant, seul ce que le script a
    lui-meme coupe est reactive.

  Regle de surete : ce script ne change jamais de scene et ne lance jamais le stream lui-meme, et ne
  s'abonne a aucun evenement de l'interface. Depuis un raccourci, ces appels attendent l'interface
  d'OBS et peuvent la figer. Il envoie un message a la page de controle (source "Compte a rebours",
  overlays/countdown.html), qui demande l'action a OBS sans rien bloquer. La scene active est lue
  directement sur la transition.

  L'etat (jeu courant, noms des scenes) est transmis par ./strim via data/obs_state.txt.
]]

obs = obslua

local ROOT = script_path():gsub("[/\\]obs[/\\]?$", "")
local DATA_DIR = ROOT .. "/data"
local STATE_FILE = DATA_DIR .. "/obs_state.txt"
local ACK_FILE = DATA_DIR .. "/obs_ack.txt"
local MUTED_FILE = DATA_DIR .. "/muted_by_strim.txt"
local CLIP_REQUEST_FILE = DATA_DIR .. "/clip_request.txt" -- lu par service.py (cree le clip Twitch)
local CONTROL_SOURCE = "Compte à rebours"
local MUSIC_SOURCE = "Musique"
local WEBCAM_SOURCES = { "Webcam", "Cadre webcam", "Rang Valorant" } -- la premiere decide (affichee ou non)
local MONITOR_NONE = obs.OBS_MONITORING_TYPE_NONE or 0 -- sortie vers le stream seulement
local MONITOR_AND_OUTPUT = obs.OBS_MONITORING_TYPE_MONITOR_AND_OUTPUT or 2 -- stream + casque

local HOTKEYS_VERSION = 8 -- a incrementer quand les raccourcis par defaut changent
local HOTKEYS = {
  { id = "strim_toggle_scene",  desc = "Strim : Jeu <-> Starting soon",            key = "OBS_KEY_F10" },
  { id = "strim_toggle_stream", desc = "Strim : lancer / couper le stream (x2)",   key = "OBS_KEY_F10", shift = true },
  { id = "strim_clip",          desc = "Strim : sauvegarder un clip",              key = "OBS_KEY_F6" },
  { id = "strim_twitch_clip",   desc = "Strim : clip Twitch",                      key = "OBS_KEY_F8" },
  { id = "strim_webcam_toggle",  desc = "Strim : webcam affichée / masquée",       key = "OBS_KEY_F12" },
  { id = "strim_music_monitor", desc = "Strim : musique dans mon casque (on/off)",  key = "OBS_KEY_F9" },
  -- Sans touche par defaut (morts comptees automatiquement) ; service.py declenche strim_deaths_inc.
  { id = "strim_deaths_inc",    desc = "Strim : +1 mort" },
  { id = "strim_deaths_dec",    desc = "Strim : -1 mort" },
  { id = "strim_deaths_reset",  desc = "Strim : morts à zéro (x2)" },
}
local CONFIRM_WINDOW = 3 -- secondes pour le second appui (couper le stream, remettre a zero)
-- Canaux audio globaux d'OBS : 1-2 = audio du bureau, 3-6 = micros/auxiliaires.
local AUDIO_CHANNELS = { 1, 2, 3, 4, 5, 6 }

local source_name = "Compteur de morts"
local text_format = "MORTS : {n}"
local game = "default"
local scenes = { starting = "Starting soon", game = "Jeu" }
local last_state = nil
local last_program = nil
local ticks = 0
local count = 0
local hotkey_ids = {}
local reset_armed_at = 0
local stop_armed_at = 0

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

-- ------------------------------------------------------------------ page de controle

-- Envoie un evenement a la page de controle (file d'attente du navigateur : non bloquant).
local function send_control(event)
  local source = obs.obs_get_source_by_name(CONTROL_SOURCE)
  if source == nil then
    obs.script_log(obs.LOG_WARNING, "Source '" .. CONTROL_SOURCE .. "' introuvable : relance ./strim")
    return
  end
  local cd = obs.calldata_create()
  obs.calldata_set_string(cd, "eventName", event)
  obs.calldata_set_string(cd, "jsonString", "{}")
  obs.proc_handler_call(obs.obs_source_get_proc_handler(source), "javascript_event", cd)
  obs.calldata_destroy(cd)
  obs.obs_source_release(source)
end

local function on_toggle_scene(pressed)
  if pressed then send_control("strim-toggle-scene") end
end

local function on_toggle_stream(pressed)
  if not pressed then return end
  if not obs.obs_frontend_streaming_active() then
    stop_armed_at = 0
    send_control("strim-stream-start")
    obs.script_log(obs.LOG_INFO, "Lancement du stream")
    return
  end
  local now = os.time()
  if now - stop_armed_at <= CONFIRM_WINDOW then
    stop_armed_at = 0
    send_control("strim-stream-stop")
    obs.script_log(obs.LOG_INFO, "Arret du stream")
  else
    stop_armed_at = now
    obs.script_log(obs.LOG_INFO, "Rappuie sur Shift+F10 dans les 3 s pour couper le stream")
  end
end

-- ------------------------------------------------------------------ compteur de morts

local function update_deaths_text()
  local source = obs.obs_get_source_by_name(source_name)
  if source == nil then return end
  local settings = obs.obs_data_create()
  obs.obs_data_set_string(settings, "text", (text_format:gsub("{n}", tostring(count))))
  obs.obs_source_update(source, settings)
  obs.obs_data_release(settings)
  obs.obs_source_release(source)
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
  if now - reset_armed_at <= CONFIRM_WINDOW then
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
  -- Demande mise en file par OBS (non bloquante).
  if obs.obs_frontend_replay_buffer_active() then
    obs.obs_frontend_replay_buffer_save()
  else
    obs.script_log(obs.LOG_WARNING, "Replay buffer inactif : relance ./strim (ou redemarre OBS)")
  end
end

local clip_requests = 0
local function on_twitch_clip(pressed)
  if not pressed then return end
  -- Simple fichier : le service de fond (service.py) appelle l'API Twitch, sans bloquer OBS.
  clip_requests = clip_requests + 1
  write_file(CLIP_REQUEST_FILE, os.time() .. "-" .. clip_requests)
end

-- Musique entendue dans le casque ou non ; la sortie vers le stream ne change pas.
local function on_music_monitor(pressed)
  if not pressed then return end
  local source = obs.obs_get_source_by_name(MUSIC_SOURCE)
  if source == nil then
    obs.script_log(obs.LOG_WARNING, "Source « " .. MUSIC_SOURCE .. " » introuvable : relance ./strim")
    return
  end
  local hearing = obs.obs_source_get_monitoring_type(source) == MONITOR_AND_OUTPUT
  obs.obs_source_set_monitoring_type(source, hearing and MONITOR_NONE or MONITOR_AND_OUTPUT)
  obs.obs_source_release(source)
  obs.script_log(obs.LOG_INFO, hearing and "Musique coupée dans le casque (toujours sur le stream)"
                                        or "Musique de nouveau dans le casque")
end

-- Webcam et cadre sur la scene de jeu. Meme appel que les raccourcis « Afficher/Masquer » integres
-- d'OBS (libobs, sans attendre l'interface). Masquee, la camera est liberee par OBS.
local function on_webcam_toggle(pressed)
  if not pressed then return end
  local scene_source = obs.obs_get_source_by_name(scenes.game)
  if scene_source == nil then return end
  local scene = obs.obs_scene_from_source(scene_source)
  local show = nil
  for _, name in ipairs(WEBCAM_SOURCES) do
    local item = obs.obs_scene_find_source(scene, name)
    if item ~= nil then
      if show == nil then show = not obs.obs_sceneitem_visible(item) end
      obs.obs_sceneitem_set_visible(item, show)
    end
  end
  obs.obs_source_release(scene_source)
  if show == nil then
    obs.script_log(obs.LOG_WARNING, "Pas de webcam dans la scene " .. scenes.game .. " : lance ./strim webcam une fois")
  end
end

local CALLBACKS = {
  strim_toggle_scene = on_toggle_scene,
  strim_toggle_stream = on_toggle_stream,
  strim_clip = on_clip,
  strim_twitch_clip = on_twitch_clip,
  strim_music_monitor = on_music_monitor,
  strim_webcam_toggle = on_webcam_toggle,
  strim_deaths_inc = function(pressed) if pressed then set_count(count + 1) end end,
  strim_deaths_dec = function(pressed) if pressed then set_count(count - 1) end end,
  strim_deaths_reset = on_reset,
}

-- ------------------------------------------------------------------ son coupe sur le Starting soon

-- Scene a l'antenne, lue sur la transition (libobs pur, sans passer par l'interface).
local function program_scene_name()
  local transition = obs.obs_get_output_source(0)
  if transition == nil then return nil end
  local name = nil
  local active = obs.obs_transition_get_active_source(transition)
  if active ~= nil then
    name = obs.obs_source_get_name(active)
    obs.obs_source_release(active)
  end
  obs.obs_source_release(transition)
  return name
end

local function muted_by_us()
  local names = {}
  for name in (read_file(MUTED_FILE) or ""):gmatch("[^\r\n]+") do names[name] = true end
  return names
end

local function apply_audio_guard(program)
  local on_screen = program == scenes.starting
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

-- ------------------------------------------------------------------ boucle (toutes les 100 ms)

local function parse_state(content)
  local values = {}
  for line in (content or ""):gmatch("[^\r\n]+") do
    local k, v = line:match("^([%w_]+)=(.*)$")
    if k then values[k] = v end
  end
  return values
end

local function poll_state()
  local content = read_file(STATE_FILE)
  if content == nil or content == last_state then return end
  last_state = content
  local values = parse_state(content)
  for _, key in ipairs({ "starting", "game" }) do
    local v = values[key .. "_scene"]
    if v and v ~= "" then scenes[key] = v end
  end
  if values.game and values.game ~= "" and values.game ~= game then
    game = values.game
    load_count()
  else
    update_deaths_text()
  end
  last_program = nil -- reapplique la coupure du son avec les noms de scenes a jour
  if values.nonce then write_file(ACK_FILE, values.nonce) end
end

local function tick()
  ticks = ticks + 1
  if ticks % 5 == 0 then poll_state() end -- fichier d'etat : toutes les 500 ms
  local program = program_scene_name()
  if program ~= nil and program ~= last_program then
    last_program = program
    apply_audio_guard(program)
  end
end

-- ------------------------------------------------------------------ interface OBS

function script_description()
  return [[<h3>strim</h3>
<p><b>F10</b> Jeu &lt;-&gt; Starting soon · <b>Shift+F10</b> lancer le stream (deux fois pour le couper)<br>
<b>F6</b> clip · <b>F8</b> clip Twitch · <b>F9</b> musique dans le casque (on/off) · <b>F12</b> webcam (on/off)<br>
Morts comptées automatiquement ; +1 / -1 / zéro à attribuer si besoin.<br>
Modifiables dans Paramètres &gt; Raccourcis clavier.</p>
<p><b>Son coupé</b> (bureau + micros) pendant le Starting soon.</p>
<p>Jeu et scènes sont choisis avec <code>./strim</code>.</p>]]
end

function script_properties()
  local props = obs.obs_properties_create()
  obs.obs_properties_add_text(props, "source_name", "Source du compteur", obs.OBS_TEXT_DEFAULT)
  obs.obs_properties_add_text(props, "text_format", "Format ({n} = morts)", obs.OBS_TEXT_DEFAULT)
  obs.obs_properties_add_button(props, "btn_inc", "+1 mort", function() set_count(count + 1) return false end)
  obs.obs_properties_add_button(props, "btn_dec", "-1 mort", function() set_count(count - 1) return false end)
  obs.obs_properties_add_button(props, "btn_reset", "Remettre à zéro", function() set_count(0) return false end)
  return props
end

function script_defaults(settings)
  obs.obs_data_set_default_string(settings, "source_name", "Compteur de morts")
  obs.obs_data_set_default_string(settings, "text_format", "MORTS : {n}")
end

function script_update(settings)
  source_name = obs.obs_data_get_string(settings, "source_name")
  text_format = obs.obs_data_get_string(settings, "text_format")
  update_deaths_text()
end

local function default_binding(hk)
  local array = obs.obs_data_array_create()
  if not hk.key then return array end -- action sans touche par defaut
  local binding = obs.obs_data_create()
  obs.obs_data_set_string(binding, "key", hk.key)
  if hk.shift then obs.obs_data_set_bool(binding, "shift", true) end
  if hk.control then obs.obs_data_set_bool(binding, "control", true) end
  obs.obs_data_array_push_back(array, binding)
  obs.obs_data_release(binding)
  return array
end

function script_load(settings)
  -- Raccourcis : valeurs par defaut au premier chargement ou quand elles changent, sinon les tiens.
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
  load_count()
  poll_state()
  obs.timer_add(tick, 100)
end

function script_save(settings)
  for _, hk in ipairs(HOTKEYS) do
    local array = obs.obs_hotkey_save(hotkey_ids[hk.id])
    obs.obs_data_set_array(settings, hk.id, array)
    obs.obs_data_array_release(array)
  end
end

function script_unload()
  obs.timer_remove(tick)
end
