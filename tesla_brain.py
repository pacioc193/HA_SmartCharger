"""
Tesla Load Manager - Brain Module (v7.3)
Feature: NO EMOJIS (Safe for AppDaemon Logs)
Includes: Climate Priority, 100% Target Fix, Smart Wake-up, User Stop Detection.
Updates: Strict Session Recovery logic + Full Verbose Logging Restored.
"""
import datetime
import inspect 
from dataclasses import dataclass, field
from typing import Optional, Callable, Tuple, List
from enum import Enum

# === CONFIGURAZIONE ===
WAKE_RETRY_INTERVAL = 15    
POWER_BUFFER_W = 250        
STABLE_GRID_WAIT = 10       
HYSTERESIS_PCT = 5          
PLUG_GRACE_SECONDS = 10

# === ENUMS ===
class Action(Enum):
    NONE = "none"
    WAKE_UP = "wake_up"
    START_CHARGE = "start_charge"
    STOP_CHARGE = "stop_charge"
    SET_AMPS = "set_amps"

class Mode(Enum):
    OFF = "Off"
    SMART = "Automatico (Smart)"
    MANUAL = "Manuale (Target)"
    MANAGEMENT_ONLY = "Gestione Only"

@dataclass
class TeslaState:
    mode: str
    target_soc: int
    dep_time: str
    battery_capacity: int
    limit_w: int
    min_amps: int
    max_amps: int
    grid_w: float
    volt: float
    wall_energy: float      
    tesla_energy: float     
    range_now: int          
    api_state: str
    chg_state: str
    soc: int
    is_plugged: bool
    clim_on: bool
    real_power_w: float
    current_amps: int = 0        
    real_amps: float = 0.0      
    car_charge_limit: int = 100
    ha_switch_on: bool = False

@dataclass
class ScheduleResult:
    """Risultato del calcolo schedule con datetime completi."""
    start_dt: Optional[datetime.datetime] = None
    end_dt: Optional[datetime.datetime] = None
    start_str: str = "--:--"
    end_str: str = "--:--"
    is_valid: bool = False
    target_limited: bool = False

@dataclass
class TeslaDecision:
    status: str = "Init"
    action: Action = Action.NONE
    reason: str = ""
    switch_cmd: Optional[bool] = None
    amps_cmd: Optional[int] = None
    wake_cmd: bool = False
    start_time: str = "--:--"
    end_time: str = "--:--"
    available_w: int = 0
    calc_amps: int = 0
    color: str = "black"
    
    sensor_info: str = ""           
    sensor_start_msg: str = ""      
    est_range_at_target: int = 0    
    session_kwh: float = 0.0        
    session_eff: float = 0.0        

    notifications: List[Tuple[str, str]] = field(default_factory=list)

class TeslaBrain:
    def __init__(self, log_callback: Optional[Callable[[str], None]] = None):
        self._log_cb = log_callback
        
        self._last_api_state: str = "unknown"
        self._last_chg_state: str = "Unknown"
        self._last_awake_time: Optional[datetime.datetime] = None
        self._grid_stable_since: Optional[datetime.datetime] = None
        
        self._last_wake_cmd: Optional[datetime.datetime] = None
        self._wake_attempts: int = 0
        
        self._session_active: bool = False
        self._was_plugged: bool = False
        self._was_switch_on: bool = False 
        self._first_run: bool = True      
        # -1 = sentinel all'avvio (inattivo), 0 = reset dopo unplug, >0 = timestamp epoch quando collegato
        self._last_plugged_at: float = -1.0
        
        self._last_start_charge_notified: Optional[datetime.datetime] = None
        self._charge_complete_notified: bool = False
        self._session_start_wall: Optional[float] = None
        self._session_start_tesla: Optional[float] = None
        self._last_end_time: str = "--:--"
        self._last_dep_time: str = ""
        self._low_voltage_notified: bool = False

    def _log(self, msg: str):
        if self._log_cb:
            ts = datetime.datetime.now().strftime("%H:%M:%S")
            self._log_cb(f"[{ts}] {msg}")



    def _send_notification(self, d: TeslaDecision, reason: str, **kwargs):
        """
        Versione PURA con VALIDAZIONE STRICT e TRACCIAMENTO CHIAMANTE:
        Solleva errore indicando la riga del file che ha chiamato questa funzione.
        """
        
        # Helper per trovare chi ha chiamato la funzione
        def get_caller_info():
            try:
                # Risale di 1 frame nello stack (il chiamante di _send_notification)
                frame = inspect.currentframe().f_back.f_back
                return f"Riga {frame.f_lineno} in {frame.f_code.co_filename.split('/')[-1]}"
            except Exception:
                return "Caller sconosciuto"

        # 1. Mappa Titoli
        title_map = {
            'plugged':            '🔌 Cavo Collegato',
            'unplugged':          '🔌 Cavo Scollegato',
            'start_charge':       '▶️ Avvio Ricarica',
            'auto_start_blocked': '⚠️ Avvio Bloccato (Cavo)',
            'recover':            '🔄 Recupero Ricarica',
            'charge_complete':    '✅ Ricarica Completata',
            'stop_charge':        '⏹️ Fine Ricarica',
            'voltage_problem':    '⚡ Problema Tensione',
        }
        title = title_map.get(reason, reason)

        # 2. Contesto
        ctx = kwargs.copy()
        if 'now' not in ctx: ctx['now'] = datetime.datetime.now().strftime('%H:%M')
        if 'reason_txt' not in ctx: ctx['reason_txt'] = getattr(d, 'reason', reason)

        # 3. Template Definiti
        templates = {
            'msg':           (15, "{msg}"),
            'mode':          (20, "📊 Modo: {mode}"),
            'detail':        (25, "ℹ️ Dettagli: {detail}"),
            'soc':           (30, "🔋 SOC: {soc}%"),
            'soc_setpoint':  (31, "🔋 SOC: {soc}% → Target: {soc_target}%"),
            'now_est_range': (40, "🛣️ Range: {range_now} km → Est: {est_range} km"),
            'range_now':     (41, "🛣️ Range: {range_now} km"),
            'est_range':     (42, "🛣️ Estimato: {est_range} km"),
            'start_end':     (55, "⏰ Start: {start_time} → Fine: {end_time}"),
            'start_time':    (50, "⏰ Start: {start_time}"),
            'end_time':      (60, "⏰ Fine Stimata: {end_time}"),
            'dep_time':      (65, "🚗 Partenza: {dep_time}"),
            'session_kwh':   (70, "⚡ Sessione: {session_kwh:.2f} kWh"),
            'session_eff':   (75, "🔋 Efficienza: {session_eff:.1f}%"),
            'volt':          (90, "⚡ Tensione: {volt}V"),
            'stop_delta':    (95, "⏱️ Ritardo: {stop_delta}s(Min 60s)"),
            'reason_txt':    (100, "📌 Info: {reason_txt}"),
            'is_recovering': (10, lambda v: "⚠️ Rilevata ricarica attiva al riavvio." if v else None),
        }

        # 4. Filtro Chiavi
        keys_to_process = set(kwargs.keys())

        if 'start_time' in keys_to_process and 'end_time' in keys_to_process:
            keys_to_process.add('start_end')
            keys_to_process.discard('start_time')
            keys_to_process.discard('end_time')
        if 'range_now' in keys_to_process and 'est_range' in keys_to_process:
            keys_to_process.add('now_est_range')
            keys_to_process.discard('range_now')
            keys_to_process.discard('est_range')
        if 'soc' in keys_to_process and 'soc_target' in keys_to_process:
            keys_to_process.add('soc_setpoint')
            keys_to_process.discard('soc')
            keys_to_process.discard('soc_target')

        unknown_keys = keys_to_process - set(templates.keys())
        
        if unknown_keys:
            caller_info = get_caller_info()
            raise ValueError(f"❌ Errore Notifica [{caller_info}]: "
                             f"Parametri passati senza template: {unknown_keys}. "
                             f"Disponibili: {list(templates.keys())}")

        # 5. Rendering
        lines = []
        sorted_keys = sorted(
            list(keys_to_process), 
            key=lambda k: templates[k][0]
        )

        for k in sorted_keys:
            tpl = templates[k][1]
            val = ctx.get(k)
            
            if k in ['start_end', 'now_est_range', 'soc_setpoint']: 
                val = True

            if val is None or val == "":
                continue

            try:
                if callable(tpl):
                    line = tpl(val)
                else:
                    line = tpl.format(**ctx)
                
                if line:
                    lines.append(line)
            except Exception as e:
                caller_info = get_caller_info()
                self._log(f"NOTIFY ERROR field '{k}': {e}")
                # Rilanciamo l'errore includendo il chiamante
                raise ValueError(f"❌ Errore Notifica [{caller_info}]: "
                                 f"Impossibile formattare il campo '{k}': {e}")

        final_msg = "\n".join(lines)
        if final_msg:
            d.notifications.append((title, final_msg))

    # === GESTIONE PRONTEZZA AUTO ===
    def _ensure_car_readiness(self, state: TeslaState, d: TeslaDecision, now: datetime.datetime) -> bool:
        self._log(f"CAR READINESS: api_state={state.api_state}, last_wake={self._last_wake_cmd}, attempts={self._wake_attempts}")
        
        api_lower = state.api_state.lower() if state.api_state else ""
        AWAKE_STATES = ["online", "awake", "charging", "driving", "updating"]
        
        if api_lower in AWAKE_STATES:
            if self._last_api_state.lower() not in AWAKE_STATES:
                self._log(f"AUTO SVEGLIA! Stato: {state.api_state}")
                self._wake_attempts = 0
            self._last_api_state = state.api_state
            return True

        MAX_WAKE_ATTEMPTS = 10
        if self._wake_attempts >= MAX_WAKE_ATTEMPTS:
            d.status = "Wake Fallito"
            d.sensor_info = f"Wake fallito dopo {MAX_WAKE_ATTEMPTS} tentativi"
            d.color = "red"
            self._log(f"ERRORE: Wake fallito dopo {MAX_WAKE_ATTEMPTS} tentativi!")
            return False

        self._last_api_state = state.api_state
        secs_since_cmd = (now - self._last_wake_cmd).total_seconds() if self._last_wake_cmd else 999

        if secs_since_cmd > WAKE_RETRY_INTERVAL:
            self._wake_attempts += 1
            self._last_wake_cmd = now
            d.status = f"In Risveglio ({self._wake_attempts}/{MAX_WAKE_ATTEMPTS})"
            d.sensor_info = f"Wake {self._wake_attempts}/{MAX_WAKE_ATTEMPTS}..."
            d.action = Action.WAKE_UP
            d.wake_cmd = True
            d.color = "orange"
            self._log(f">>> INVIO WAKE #{self._wake_attempts}")
        else:
            wait_rem = int(WAKE_RETRY_INTERVAL - secs_since_cmd)
            d.status = f"Attesa Reazione ({wait_rem}s)"
            d.sensor_info = f"Attesa Reazione ({wait_rem}s)..."
            d.action = Action.NONE
            d.color = "orange"
        
        return False

    def _update_session_stats(self, state: TeslaState, d: TeslaDecision):
        if not state.is_plugged:
            d.session_kwh = 0.0
            d.session_eff = 0.0
            self._log(f"SESSION STATS: Cavo scollegato -> reset stats")
            return
            
        if self._session_active and self._session_start_wall is None:
            self._session_start_wall = state.wall_energy
            self._session_start_tesla = state.tesla_energy
            self._log(f"SESSION STATS: Nuova sessione! wall_start={state.wall_energy:.3f} kWh | tesla_start={state.tesla_energy:.3f} kWh")
            
        if self._session_start_wall is not None:
            delta_wall = max(0, state.wall_energy - self._session_start_wall)
            delta_tesla = max(0, state.tesla_energy - self._session_start_tesla)
            d.session_kwh = delta_wall
            d.session_eff = (delta_tesla / delta_wall * 100.0) if delta_wall > 0.01 else 0.0
            
            # DEBUG LOG DETTAGLIATO (RIPRISTINATO)
            self._log(f"SESSION STATS: wall_now={state.wall_energy:.3f} - wall_start={self._session_start_wall:.3f} = delta_wall={delta_wall:.3f} kWh")
            self._log(f"SESSION STATS: tesla_now={state.tesla_energy:.3f} - tesla_start={self._session_start_tesla:.3f} = delta_tesla={delta_tesla:.3f} kWh")
            self._log(f"SESSION STATS: Efficienza = {delta_tesla:.3f} / {delta_wall:.3f} * 100 = {d.session_eff:.1f}%")

    def _detect_events(self, state: TeslaState, d: TeslaDecision, should_charge: bool):
        now = datetime.datetime.now()
        
        # === CAVO COLLEGATO ===
        if state.is_plugged and not self._was_plugged:
            is_recovering = state.chg_state == "Charging"
            
            if is_recovering:
                # mantieni l'informazione che abbiamo notificato l'avvio in precedenza
                self._last_start_charge_notified = now

            # Ora la creazione del messaggio è centralizzata in _send_notification.
            # Passiamo lo stato e il flag is_recovering: la funzione deciderà il testo completo.
            self._send_notification(
                d,
                'plugged',
                range_now= state.range_now,
                est_range=d.est_range_at_target,
                start_time=d.start_time,
                end_time=d.end_time,
                is_recovering=is_recovering,
                mode=state.mode,
                soc=state.soc,
                soc_target=state.target_soc
            )
            self._session_start_wall = state.wall_energy 
            self._session_start_tesla = state.tesla_energy
            self._charge_complete_notified = False
            # segna il tempo di inserimento del cavo
            try:
                self._last_plugged_at = now.timestamp()
                self._log("EVENT: Inserimento cavo - imposto _last_plugged_at")
            except Exception:
                pass
            if not is_recovering:
                self._last_start_charge_notified = None

        # === CAVO SCOLLEGATO ===
        elif not state.is_plugged and self._was_plugged:
            self._send_notification(d,
                                     'unplugged',
                                      session_kwh=d.session_kwh,
                                      soc=state.soc)
            self._session_active = False
            self._charge_complete_notified = False
            self._low_voltage_notified = False
            # reset timestamp plug
            try:
                self._last_plugged_at = 0.0
                self._log("EVENT: Cavo scollegato - reset _last_plugged_at")
            except Exception:
                pass

        # === AVVIO RICARICA ===
        if d.action == Action.START_CHARGE:
            should_notify = True
            if self._last_start_charge_notified is not None:
                if (now - self._last_start_charge_notified).total_seconds() < 300:
                    should_notify = False
            
            if should_notify:
                self._send_notification(d, 'start_charge', target=state.target_soc, end_time=d.end_time)
                self._last_start_charge_notified = now
                self._charge_complete_notified = False

        # === FINE / COMPLETATA ===
        # Send completion notification when the car reports "Complete" even if
        # the internal session flag was cleared earlier. Use _charge_complete_notified
        # to avoid duplicate notifications.
        # Completion logic: handle stop, car-reported 'Complete' or internal
        # reason 'Target Raggiunto'. Use _charge_complete_notified to avoid
        # duplicate notifications.
        if ((d.action == Action.STOP_CHARGE and self._session_active and not self._charge_complete_notified)
           or (state.chg_state == "Complete" and not self._charge_complete_notified)
           or (getattr(d, 'reason', '') == "Target Raggiunto" and not self._charge_complete_notified)):
            # Determine notification type and detail, then call send_notification once
            reason_val = getattr(d, 'reason', '')
            if reason_val == "Target Raggiunto" or state.soc >= state.target_soc:
                notify_type = 'charge_complete'
                detail_text = "SOC Target Raggiunto"
            elif state.chg_state == "Complete":
                notify_type = 'charge_complete'
                detail_text = "Carica completata automaticamente dall'auto"
            else:
                notify_type = 'stop_charge'
                detail_text = "Stop Manuale o Pausa"

            self._send_notification(
                d,
                notify_type,
                soc=state.soc,
                range_now=state.range_now,
                session_kwh=d.session_kwh,
                session_eff=d.session_eff,
                detail=detail_text,
            )

            self._charge_complete_notified = True
            self._session_active = False

        # === CHECK TENSIONE / CORRENTE LIMITATA ===
        if state.chg_state == "Charging" and d.amps_cmd and state.real_amps > 0:
            amp_diff = d.amps_cmd - state.real_amps
            if amp_diff >= 2:
                if not self._low_voltage_notified:
                    # delegate full message creation to _send_notification using structured fields
                    self._send_notification(
                        d,
                        'voltage_problem',
                        target=d.amps_cmd,
                        real_amps=state.real_amps,
                        volt=state.volt,
                    )
                    self._log(f"WARNING: Corrente limitata! Richiesti {d.amps_cmd}A, Reali {state.real_amps}A")
                    self._low_voltage_notified = True
            else:
                self._low_voltage_notified = False 
        else:
             if state.chg_state != "Charging":
                self._low_voltage_notified = False

        self._was_plugged = state.is_plugged

    def _calculate_schedule(self, state: TeslaState) -> ScheduleResult:
        result = ScheduleResult()
        
        if state.mode not in [Mode.SMART.value, Mode.MANUAL.value]:
            return result
        
        try:
            now = datetime.datetime.now()
            effective_target = min(state.target_soc, state.car_charge_limit)
            result.target_limited = state.car_charge_limit < state.target_soc
            kwh_needed = max(0, ((effective_target - state.soc) / 100.0) * state.battery_capacity)
            
            if kwh_needed <= 0:
                result.start_str = "Target OK"
                result.end_str = f"Limite ({state.car_charge_limit}%)" if result.target_limited else "Target OK"
                return result
            
            # Calcolo potenza
            if state.chg_state == "Charging" and state.real_amps > 1:
                amps_for_calc = float(state.real_amps)
            else:
                amps_for_calc = max(1.0, float(state.max_amps) * 0.8)

            avg_power_kw = (amps_for_calc * 230.0) / 1000.0 
            hours_needed = (kwh_needed / avg_power_kw) * 1.0 
            
            def format_end_str(end_dt: datetime.datetime) -> str:
                end_str = end_dt.strftime("%H:%M")
                return f"{end_str} ({state.car_charge_limit}%)" if result.target_limited else end_str
            
            # LOGICA MANUALE
            if state.mode == Mode.MANUAL.value:
                result.start_dt = now
                result.end_dt = now + datetime.timedelta(hours=hours_needed)
                result.start_str = "ADESSO"
                result.end_str = format_end_str(result.end_dt)
                result.is_valid = True
                self._log_schedule_change(state, "manual", result.end_str, "")
                return result
            
            # LOGICA SMART
            dh, dm = map(int, state.dep_time.split(':'))
            dep_dt = now.replace(hour=dh, minute=dm, second=0, microsecond=0)
            if dep_dt <= now: dep_dt += datetime.timedelta(days=1)
            
            if state.chg_state == "Charging" and state.ha_switch_on:
                result.start_dt = now
                result.start_str = "ADESSO"
                result.end_dt = now + datetime.timedelta(hours=hours_needed)
                result.end_str = format_end_str(result.end_dt)
                result.is_valid = True
                if self._last_end_time != result.end_str:
                     self._log(f"SCHEDULE: In Carica -> Fine ricalcolata su ADESSO: {result.end_str}")
                self._last_end_time = result.end_str
                return result
            
            result.start_dt = dep_dt - datetime.timedelta(hours=hours_needed)
            result.is_valid = True
            
            if result.start_dt <= now:
                result.end_dt = now + datetime.timedelta(hours=hours_needed)
                result.start_str = "ADESSO"
            else:
                result.end_dt = dep_dt
                result.start_str = result.start_dt.strftime("%H:%M")
            
            result.end_str = format_end_str(result.end_dt)
            self._log_schedule_change(state, "smart", result.end_str, dep_dt.strftime("%H:%M"))
            return result
            
        except Exception as e:
            self._log(f"SCHEDULE ERROR: {e}")
            result.start_str = "ERR"
            result.end_str = "ERR"
            return result

    def _log_schedule_change(self, state: TeslaState, status: str, new_end: str, dep_time: str):
        """Log quando l'orario di fine cambia durante una sessione."""
        if self._last_dep_time and self._last_dep_time != dep_time:
            self._log(f"SCHEDULE: Orario partenza cambiato da {self._last_dep_time} a {dep_time}")
        if self._session_active and self._last_end_time not in ["--:--", "ERR", "Target OK"]:
            if self._last_end_time != new_end:
                self._log(f"SCHEDULE: Fine ricarica cambiata da {self._last_end_time} a {new_end} (sessione {status})")
        self._last_end_time = new_end
        self._last_dep_time = dep_time

    def _calculate_power_budget(self, state: TeslaState) -> Tuple[int, int]:
        house_load = int(state.grid_w) - int(state.real_power_w)
        available_w = int(state.limit_w - POWER_BUFFER_W - house_load)
        voltage = state.volt if state.volt > 200 else 230
        calc_amps = int(available_w / voltage)
        calc_amps = max(0, min(calc_amps, state.max_amps))
        
        # LOG VERBOSI RIPRISTINATI
        self._log(f"POWER BUDGET: Grid={int(state.grid_w)}W - CarPower={int(state.real_power_w)}W = HouseLoad={house_load}W")
        self._log(f"POWER BUDGET: Limit={int(state.limit_w)}W - Buffer={POWER_BUFFER_W}W - House={house_load}W = Available={available_w}W")
        self._log(f"POWER BUDGET: Available={available_w}W / Volt={voltage}V = {available_w/voltage:.1f}A -> Clamped={calc_amps}A (min={state.min_amps}, max={state.max_amps})")
        
        return available_w, calc_amps

    def _evaluate_charging_desire(self, d: TeslaDecision, state: TeslaState, now: datetime.datetime, schedule: ScheduleResult, switch_just_turned_on: bool, prev_last_plugged_at: float, plug_inserted_now: bool) -> Tuple[bool, str, str, str]:
        start_time_str = schedule.start_str
        
        # 0. SCOLLEGATO
        if not state.is_plugged:
            self._session_active = False
            display_start = start_time_str if start_time_str not in ["--:--", "ERR", "Target OK"] else "---"
            self._log(f"EVAL: Cavo scollegato -> False")
            return False, "Scollegata", "Scollegata", display_start

        # 1. CLIMA
        if state.clim_on: 
            self._log(f"EVAL: Clima attivo -> True (priorita' assoluta)")
            return True, "Clima Attivo", "Clima Attivo - Ricarica Forzata", start_time_str

        # 2. AUTO COMPLETE
        if state.chg_state.lower() == "complete":
            self._session_active = False
            self._log(f"EVAL: Auto segnala Complete -> False")
            return False, "Carica Completa", "Carica Completa (Auto)", "Completato"

        # 3. TARGET RAGGIUNTO
        # Nota: se il target software è 100% oppure il limite auto è inferiore al target software
        # (es. auto-setpoint < software-setpoint), non forzare lo stop qui: lasciare che la
        # vettura termini la sessione e segnali 'Complete'. In questi casi manteniamo la
        # richiesta di carica fino a quando l'auto non riporta chg_state == 'Complete'.
        if state.soc >= state.target_soc:
            if state.target_soc == 100 or state.car_charge_limit < state.target_soc:
                self._log(f"EVAL: SOC {state.soc}% >= Target {state.target_soc}% but special-case (100% or auto-limit lower) -> keep until Complete")
                return True, "In Carica (Attesa Complete)", f"SOC {state.soc}% >= Target {state.target_soc}% (mantieni fino a Complete)", "ADESSO"
            self._session_active = False
            self._log(f"EVAL: SOC {state.soc}% >= Target {state.target_soc}% -> False")
            return False, "Target Raggiunto", f"SOC {state.soc}% >= Target {state.target_soc}%", "Target OK"

        # 4. LIMITE AUTO (Override)
        # Se il limite auto è inferiore al target software e l'auto sta caricando, non fermiamo
        # la ricarica qui: aspettiamo che la macchina dichiari 'Complete'.
        if state.soc >= state.car_charge_limit and state.target_soc > state.car_charge_limit:
            if state.target_soc == 100 or state.car_charge_limit < state.target_soc:
                self._log(f"EVAL: SOC {state.soc}% >= Limite Auto {state.car_charge_limit}% but special-case -> keep until Complete")
                return True, "In Carica (Attesa Complete)", f"SOC {state.soc}% >= Limite Auto {state.car_charge_limit}% (mantieni fino a Complete)", "ADESSO"
            self._session_active = False
            self._log(f"EVAL: SOC {state.soc}% >= Limite Auto {state.car_charge_limit}% -> False")
            return False, "Limite Auto", f"Limite auto {state.car_charge_limit}% raggiunto", "Limite Auto"

        # ============================================
        # 4b. SESSIONE GIA' ATTIVA
        # ============================================
        if self._session_active and state.chg_state == "Charging":
            self._log(f"EVAL: Sessione attiva e Charging -> True (mantieni sessione)")
            return True, "In Carica", f"Sessione attiva -> {state.target_soc}%", "ADESSO"

        # ============================================
        # 4c. RECUPERO SESSIONE STRICT
        # ============================================
        if not self._session_active and state.chg_state == "Charging":
            should_recover = False
            rec_reason = ""

            # Caso 1: Primo avvio script -> recover se sentinel -1
            if self._first_run and prev_last_plugged_at == -1:
                should_recover = True
                rec_reason = "Primo avvio script"
            # Caso 2: Switch manuale OFF->ON
            elif switch_just_turned_on:
                should_recover = True
                rec_reason = "Switch attivato manualmente"
            # Caso 3: cavo inserito in questo ciclo -> probabile auto-start, non recover
            elif plug_inserted_now:
                self._log(f"EVAL: Avvio ricarica subito dopo inserimento cavo -> Auto-start rilevato, non recupero sessione")
                self._send_notification(d, 'auto_start_blocked', delta=0, when='immediate')
                return False, "Auto-Start Cavo", "Avvio da inserimento cavo (skip recover)", start_time_str
            # Caso 4: cavo inserito poco prima (within grace) -> auto-start, non recover
            elif prev_last_plugged_at and prev_last_plugged_at > 0:
                try:
                    delta = (now.timestamp() - float(prev_last_plugged_at))
                except Exception:
                    delta = 9999
                if delta < PLUG_GRACE_SECONDS:
                    self._log(f"EVAL: Avvio ricarica entro {PLUG_GRACE_SECONDS}s dall'inserimento cavo ({int(delta)}s) -> Auto-start, non recover")
                    self._send_notification(d, 'auto_start_blocked', stop_delta=int(delta))
                    return False, "Auto-Start Cavo", f"Avvio entro {int(delta)}s dall'inserimento cavo", start_time_str
            # Caso 5: cavo era già collegato e la carica è partita -> recover e segna come ripresa/manuale
            if self._was_plugged:
                should_recover = True
                rec_reason = "Ripresa/manuale (cavo già collegato)"

            if should_recover:
                self._session_active = True
                self._log(f"EVAL: Recupero sessione! Motivo: {rec_reason} -> True")
                return True, "In Carica", rec_reason, start_time_str
            else:
                self._log(f"EVAL: Auto in carica ma sessione non attiva e nessun trigger valido -> Ignora (lascia decidere a schedule)")

        # 5. GESTIONE ONLY
        if state.mode == Mode.MANAGEMENT_ONLY.value:
            is_charging = state.chg_state == "Charging"
            self._log(f"EVAL: Gestione Only, chg_state={state.chg_state} -> {is_charging}")
            return is_charging, "Gestione Only", "Solo Gestione Potenza", "---"
        
        # 6. MANUALE
        elif state.mode == Mode.MANUAL.value:
            self._log(f"EVAL: Modo Manuale -> True")
            return True, "Manuale", f"Carica Manuale -> {state.target_soc}%", "ADESSO"
        
        # 7. SMART
        elif state.mode == Mode.SMART.value:
            if not schedule.is_valid or schedule.start_dt is None:
                self._log(f"EVAL SMART: Schedule non valido -> False")
                return False, "Attesa Orario", "In attesa orario partenza", start_time_str
            
            dh, dm = map(int, state.dep_time.split(':'))
            dep_dt = now.replace(hour=dh, minute=dm, second=0, microsecond=0)
            if dep_dt <= now: dep_dt += datetime.timedelta(days=1)
            
            start_dt = schedule.start_dt
            
            self._log(f"EVAL SMART: now={now.strftime('%Y-%m-%d %H:%M')} | start={start_dt.strftime('%Y-%m-%d %H:%M')} | dep={dep_dt.strftime('%Y-%m-%d %H:%M')}")
            
            if now >= start_dt and now < dep_dt:
                self._log(f"EVAL SMART: Nella finestra di carica -> True")
                return True, "Orario Start", f"Smart: Ricarica fino a {state.target_soc}%", start_time_str
            else:
                if start_dt > now:
                    wait_secs = (start_dt - now).total_seconds()
                    hours = int(wait_secs // 3600)
                    mins = int((wait_secs % 3600) // 60)
                    self._log(f"EVAL SMART: Attesa {hours}h {mins}m -> False")
                    return False, "Attesa Orario", f"Inizio tra {hours}h {mins}m", start_time_str
                else:
                    self._log(f"EVAL SMART: Finestra passata -> False (prossimo ciclo)")
                    return False, "Attesa Orario", "Prossimo ciclo domani", start_time_str
        
        self._log(f"EVAL: Modo sconosciuto '{state.mode}' -> False")
        return False, "Modo Sconosciuto", "Modo non riconosciuto", "---"
            
    def decide(self, state: TeslaState) -> TeslaDecision:
        d = TeslaDecision()
        now = datetime.datetime.now()
        prev_session_active = self._session_active
        
        switch_just_turned_on = state.ha_switch_on and not self._was_switch_on
        
        if switch_just_turned_on:
             self._log("INPUT: Switch attivato manualmente (OFF->ON)")
        
        self._log("="*30)
        self._log(f"INPUT: Grid={state.grid_w}W | CarPower={state.real_power_w}W | SOC={state.soc}%")

        d.available_w, d.calc_amps = self._calculate_power_budget(state)
        
        schedule = self._calculate_schedule(state)
        d.start_time = schedule.start_str
        d.end_time = schedule.end_str
        d.est_range_at_target = int((state.range_now / state.soc) * state.target_soc) if state.soc > 0 else 0

        if self._session_active and self._was_switch_on and not state.ha_switch_on:
            self._send_notification(d, 'stop_charge', msg="Stop Manuale (switch)")
            self._session_active = False
            self._log("STOP UTENTE: Switch HA spento manualmente -> Reset Sessione")
            d.status = "Stop Utente"
            d.sensor_info = "Stop manuale (switch)"
            d.reason = "Stop Utente"
            self._was_switch_on = state.ha_switch_on
            self._last_chg_state = state.chg_state
            self._first_run = False 
            self._detect_events(state, d, False)
            return d

        if self._session_active and state.chg_state == "Stopped" and self._last_chg_state == "Charging":
            if state.chg_state != "Complete" and d.calc_amps >= state.min_amps:
                # Invio notifica: la ricarica è stata fermata dall'auto (stop utente)
                self._send_notification(d, 'stop_charge', msg="Ricarica fermata dall'auto", soc=state.soc)
                self._session_active = False
                self._log("STOP UTENTE: Ricarica fermata dall'auto -> Reset Sessione")
        
        self._was_switch_on = state.ha_switch_on
        self._last_chg_state = state.chg_state

        if state.mode == Mode.OFF.value:
            d.status = "Sistema OFF"
            d.sensor_info = "Sistema Spento"
            d.sensor_start_msg = "OFF"
            if state.chg_state == "Charging":
                d.switch_cmd = False 
                d.action = Action.STOP_CHARGE
            self._update_session_stats(state, d)
            self._first_run = False
            self._detect_events(state, d, False)
            return d

        # Gestione last_plugged_at: salva valore precedente per decisioni di recover
        prev_last_plugged = self._last_plugged_at
        plug_inserted_now = state.is_plugged and not self._was_plugged
        if plug_inserted_now:
            try:
                self._last_plugged_at = now.timestamp()
                self._log("INPUT: Inserimento cavo rilevato - aggiornato _last_plugged_at")
            except Exception:
                pass
        elif not state.is_plugged and self._was_plugged:
            try:
                self._last_plugged_at = 0.0
                self._log("INPUT: Cavo scollegato - reset _last_plugged_at")
            except Exception:
                pass

        should, reason, info, start_msg = self._evaluate_charging_desire(d, state, now, schedule, switch_just_turned_on, prev_last_plugged, plug_inserted_now)

        if should and state.chg_state == "Charging" and not prev_session_active:
            self._send_notification(d, 'recover', 
                                    detail=info, 
                                    soc=state.soc, 
                                    soc_target=state.target_soc, 
                                    end_time=d.end_time,
                                    start_time=start_msg,
                                    range_now=state.range_now,
                                    est_range=d.est_range_at_target)

        
        d.reason = reason
        d.sensor_info = info
        d.sensor_start_msg = start_msg

        self._update_session_stats(state, d)

        # NOTE: completion notifications for target reached are handled in
        # _detect_events to centralize end-of-session logic and avoid
        # duplicate messages.


        if should and d.calc_amps < state.min_amps:
            d.status = "OVERLOAD"
            d.reason = f"Overload (<{state.min_amps}A)"
            d.sensor_info = f"Sovraccarico Rete (disp. {d.available_w}W)"
            d.action = Action.STOP_CHARGE
            d.switch_cmd = False
            d.amps_cmd = state.min_amps
            d.color = "red"
            self._grid_stable_since = None
            self._first_run = False
            self._detect_events(state, d, should)
            return d

        if not should:
            d.status = f"Standby"
            d.color = "blue"
            if state.chg_state == "Charging" and not state.clim_on:
                 d.action = Action.STOP_CHARGE
                 d.switch_cmd = False
            self._first_run = False
            self._detect_events(state, d, should)
            return d

        # === ESECUZIONE ===
        
        is_ready = self._ensure_car_readiness(state, d, now)
        if not is_ready:
            self._first_run = False
            self._detect_events(state, d, should)
            return d

        is_charging = state.chg_state == "Charging"
        if not is_charging and not state.clim_on:
            if self._grid_stable_since is None:
                self._grid_stable_since = now
                d.status = "Check Rete..."
                d.sensor_info = f"Attesa stabilità ({STABLE_GRID_WAIT}s)..."
                d.color = "orange"
                self._first_run = False
                self._detect_events(state, d, should)
                return d
            
            elapsed = (now - self._grid_stable_since).total_seconds()
            if elapsed < STABLE_GRID_WAIT:
                remain = int(STABLE_GRID_WAIT - elapsed)
                d.status = f"Rete Stabile ({remain}s)"
                d.sensor_info = f"Avvio tra {remain}s..."
                d.color = "orange"
                self._first_run = False
                self._detect_events(state, d, should)
                return d
        
        if is_charging: self._grid_stable_since = None 

        target_amps = max(state.min_amps, min(d.calc_amps, state.max_amps))
        est_kw = (target_amps * state.volt) / 1000.0

        d.status = f"Carica @ {target_amps}A ({est_kw:.1f} kW)"
        
        if is_charging and state.real_amps > 0:
            diff = target_amps - state.real_amps
            if diff >= 2:
                d.status = f"⚠️ Limitata ({state.real_amps:.0f}/{target_amps}A)"

        d.switch_cmd = True
        d.color = "green"
        self._session_active = True

        if not is_charging:
             d.action = Action.START_CHARGE
             d.amps_cmd = target_amps
        elif state.current_amps != target_amps:
             d.action = Action.SET_AMPS
             d.amps_cmd = target_amps
        else:
             d.action = Action.NONE
        
        if state.chg_state == "Charging":
            d.sensor_info = f"Target: {state.target_soc}% • Fine: {d.end_time}"

        self._first_run = False
        self._detect_events(state, d, should)
        return d