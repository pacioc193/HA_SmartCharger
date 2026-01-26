"""
Tesla Load Manager - Brain Module (v7.7)
Feature: DATA GUARD & LOG BUFFERING
Includes: 
- Sensor sanity check (Power vs Amps*Volts) with auto-patching.
- Log buffering: Prints only on Actions, State Changes, or Errors.
"""
import datetime
import inspect 
from dataclasses import dataclass, field
from typing import Optional, Callable, Tuple, List
from enum import Enum

# === CONFIGURATION ===
WAKE_RETRY_INTERVAL = 15    
POWER_BUFFER_W = 250        
STABLE_GRID_WAIT = 60      
HYSTERESIS_PCT = 5          
PLUG_GRACE_SECONDS = 10
NOTIFICATION_TIMES = 1 
AMPS_RAMP_UP_STEP = 0.2
LOW_VOLTAGE_TIMEOUT = 30
DATA_VALIDATION_THRESHOLD = 0.20  # 20% max deviation
DATA_VALIDATION_MIN_AMPS = 2.0    # Minimum amps to perform check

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
    est_range_at_target_auto_limit: int = 0
    session_kwh: float = 0.0        
    session_eff: float = 0.0        

    notifications: List[Tuple[str, str]] = field(default_factory=list)

class TeslaBrain:
    def __init__(self, log_callback: Optional[Callable[[str], None]] = None):
        self._log_cb = log_callback
        self._log_buffer: List[str] = []  # Log buffer
        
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
        self._last_plugged_at: float = -1.0
        
        self._last_start_charge_notified: Optional[datetime.datetime] = None
        self._charge_complete_notified: bool = False
        self._waiting_complete_notified: bool = False
        self._gestione_only_overload_pause: bool = False
        self._pending_recovery_notification: bool = False

        self._last_cmd_amps: float = 5.0

        self._session_start_wall: Optional[float] = None
        self._session_start_tesla: Optional[float] = None
        self._last_end_time: str = "--:--"
        self._last_dep_time: str = ""
        self._low_voltage_notified: bool = False
        
        # SOC Milestone tracking (every 10%)
        self._last_milestone_soc: int = 0
        self._last_milestone_time: Optional[datetime.datetime] = None
        self._last_milestone_kwh: float = 0.0
        
        # Low voltage tracking (30s persistence)
        self._low_voltage_since: Optional[datetime.datetime] = None
        self._low_voltage_threshold_secs: int = LOW_VOLTAGE_TIMEOUT
        
        # Data sanity
        self._last_data_error_notified: Optional[datetime.datetime] = None

    def _log(self, msg: str):
        """Buffer logs instead of printing immediately."""
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self._log_buffer.append(f"[{ts}] {msg}")

    def _flush_logs(self):
        """Flush the buffer to the actual callback."""
        if self._log_cb:
            for line in self._log_buffer:
                self._log_cb(line)
        self._log_buffer.clear()

    def _clear_logs(self):
        """Clear buffer without printing."""
        self._log_buffer.clear()

    def _send_notification(self, d: TeslaDecision, reason: str, **kwargs):
        """Pure notification handler with strict validation."""
        def get_caller_info():
            try:
                frame = inspect.currentframe().f_back.f_back
                return f"Line {frame.f_lineno} in {frame.f_code.co_filename.split('/')[-1]}"
            except Exception:
                return "Unknown Caller"

        title_map = {
            'plugged':            '🔌 Cavo Collegato',
            'unplugged':          '🔌 Cavo Scollegato',
            'start_charge':       '▶️ Ricarica Avviata',
            'resume_charge':      '⏯️ Ricarica Ripristinata',
            'waiting_complete':   '⏳ Attesa Completamento',
            'auto_start_blocked': '⚠️ Avvio Bloccato (Cavo)',
            'recover':            '🔄 Recupero Sessione',
            'charge_complete':    '✅ Ricarica Completata',
            'stop_charge':        '⏹️ Fine Ricarica',
            'stop_overload':      '⚠️ Stop per Sovraccarico',
            'voltage_problem':    '⚡ Problema Tensione',
            'soc_milestone':      '🔋 Milestone Raggiunto',
            'sensor_fault':       '⚠️ Anomalia Sensori',  # New
        }
        title = title_map.get(reason, reason)

        ctx = kwargs.copy()
        if 'now' not in ctx: ctx['now'] = datetime.datetime.now().strftime('%H:%M')
        if 'reason_txt' not in ctx: ctx['reason_txt'] = getattr(d, 'reason', reason)

        templates = {
            'msg':           (15, "{msg}"),
            'mode':          (20, "📊 Modo: {mode}"),
            'detail':        (25, "ℹ️ Dettagli: {detail}"),
            'soc':           (30, "🔋 SOC: {soc}%"),
            'soc_setpoint':  (31, "🔋 SOC: {soc}% → Target: {soc_target}%"),
            'car_limit':     (32, "🔒 Limite Auto: {car_limit}%"),
            'now_est_range': (40, "🛣️ Range: {range_now} km → Est: {est_range} km"),
            'range_now':     (41, "🛣️ Range: {range_now} km"),
            'est_range':     (42, "🛣️ Estimato: {est_range} km"),
            'start_end':     (55, "⏰ Start: {start_time} → Fine: {end_time}"),
            'start_time':    (50, "⏰ Start: {start_time}"),
            'end_time':      (60, "⏰ Fine Stimata: {end_time}"),
            'dep_time':      (65, "🚗 Partenza: {dep_time}"),
            'session_kwh':   (70, "⚡ Sessione: {session_kwh:.2f} kWh"),
            'session_eff':   (75, "🔋 Efficienza: {session_eff:.1f}%"),
            'milestone_kwh': (76, "⚡ Energia: {milestone_kwh:.2f} kWh"),
            'milestone_time':(77, "⏱️ Tempo: {milestone_time}"),
            'target_amp':    (80, "🎯 Amperaggio Target: {target_amp}A"),
            'real_amps':     (85, "🔌 Corrente Reale: {real_amps}A"),
            'volt':          (90, "⚡ Tensione: {volt}V"),
            'calc_power':    (91, "🧮 Pot. Calcolata: {calc_power:.0f}W"), # New
            'sensor_power':  (92, "📉 Pot. Sensore: {sensor_power:.0f}W"), # New
            'stop_delta':    (95, "⏱️ Ritardo: {stop_delta}s(Min 60s)"),
            'reason_txt':    (100, "📌 Info: {reason_txt}"),
            'is_recovering': (10, lambda v: "⚠️ Rilevata ricarica attiva al riavvio." if v else None),
        }

        keys_to_process = set(kwargs.keys())
        # Processing keys logic same as before...
        if 'start_time' in keys_to_process and 'end_time' in keys_to_process:
            keys_to_process.add('start_end'); keys_to_process.discard('start_time'); keys_to_process.discard('end_time')
        if 'range_now' in keys_to_process and 'est_range' in keys_to_process:
            keys_to_process.add('now_est_range'); keys_to_process.discard('range_now'); keys_to_process.discard('est_range')
        if 'soc' in keys_to_process and 'soc_target' in keys_to_process:
            keys_to_process.add('soc_setpoint'); keys_to_process.discard('soc'); keys_to_process.discard('soc_target')

        lines = []
        sorted_keys = sorted(list(keys_to_process), key=lambda k: templates.get(k, (999, ""))[0])

        for k in sorted_keys:
            if k not in templates: continue
            tpl = templates[k][1]
            val = ctx.get(k)
            if k in ['start_end', 'now_est_range', 'soc_setpoint']: val = True
            if val is None or val == "": continue

            try:
                if callable(tpl): line = tpl(val)
                else: line = tpl.format(**ctx)
                if line: lines.append(line)
            except Exception as e:
                self._log(f"NOTIFY ERROR field '{k}': {e}")
                # Don't re-raise, try to continue
                
        final_msg = "\n".join(lines)
        if final_msg:
            d.notifications.append((title, final_msg))

    def _validate_sensor_data(self, state: TeslaState, d: TeslaDecision) -> bool:
        """
        Check consistency between Real Power (Sensor) and Calc Power (Amps * Volt).
        If deviation > 20% and Amps > 2, treat as sensor failure and PATCH the state.
        Returns True if an error was detected and patched.
        """
        # Skip check if not significant current flow
        if state.real_amps < DATA_VALIDATION_MIN_AMPS:
            return False

        calculated_power = state.real_amps * state.volt
        sensor_power = state.real_power_w
        
        # Calculate deviation
        # Handle sensor_power near zero or negative specially
        diff = abs(sensor_power - calculated_power)
        
        # Logic: If calc is 3000W and sensor is -1W, diff is 3001W.
        # Threshold: 20% of calculated power (e.g. 600W for 3000W)
        threshold = calculated_power * DATA_VALIDATION_THRESHOLD
        
        is_invalid = False
        if sensor_power < 0:
            is_invalid = True # Negative power during charging is physically impossible here
        elif diff > threshold:
            is_invalid = True
            
        if is_invalid:
            msg = f"DATA GUARD: Sensor Anomaly! Sensor={sensor_power}W vs Calc={calculated_power:.0f}W (Diff={diff:.0f}W)"
            self._log(msg)
            
            # Throttle notification (1 every 5 minutes)
            now = datetime.datetime.now()
            should_notify = True
            if self._last_data_error_notified and (now - self._last_data_error_notified).total_seconds() < 300:
                should_notify = False
                
            if should_notify:
                self._send_notification(d, 'sensor_fault', 
                                        msg="Discrepanza sensori rilevata. Uso valori calcolati.",
                                        real_amps=state.real_amps, 
                                        volt=state.volt, 
                                        calc_power=calculated_power, 
                                        sensor_power=sensor_power)
                self._last_data_error_notified = now

            # *** CRITICAL PATCH ***
            # Overwrite the state value so calculations downstream use the correct physics
            self._log(f"DATA GUARD: Patching state.real_power_w from {state.real_power_w} to {calculated_power:.0f}")
            state.real_power_w = calculated_power
            return True
            
        return False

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
        
        # Initialize session values when charging is active (fallback if _detect_events hasn't run yet)
        if state.chg_state == "Charging" and self._session_start_wall is None:
            self._session_start_wall = state.wall_energy
            self._session_start_tesla = state.tesla_energy
            self._log(f"SESSION STATS: Init sessione (charging detected)! wall_start={state.wall_energy:.3f} kWh | tesla_start={state.tesla_energy:.3f} kWh")
            
        if self._session_start_wall is not None:
            delta_wall = max(0, state.wall_energy - self._session_start_wall)
            delta_tesla = max(0, state.tesla_energy - self._session_start_tesla)
            d.session_kwh = delta_wall
            d.session_eff = (delta_tesla / delta_wall * 100.0) if delta_wall > 0.01 else 0.0
            
            # FULL VERBOSE MATH LOGS
            self._log(f"SESSION STATS: wall_now={state.wall_energy:.3f} - wall_start={self._session_start_wall:.3f} = delta_wall={delta_wall:.3f} kWh")
            self._log(f"SESSION STATS: tesla_now={state.tesla_energy:.3f} - tesla_start={self._session_start_tesla:.3f} = delta_tesla={delta_tesla:.3f} kWh")
            self._log(f"SESSION STATS: Efficienza = {delta_tesla:.3f} / {delta_wall:.3f} * 100 = {d.session_eff:.1f}%")

    def _calculate_schedule(self, state: TeslaState) -> ScheduleResult:
        result = ScheduleResult()
        
        if state.mode not in [Mode.SMART.value, Mode.MANUAL.value, Mode.MANAGEMENT_ONLY.value]:
            return result
        
        try:
            now = datetime.datetime.now()
            
            if state.mode == Mode.MANAGEMENT_ONLY.value:
                effective_target = state.car_charge_limit
                result.target_limited = False
            else:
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
                volt_for_calc = state.volt if state.volt > 200 else 230.0
            else:
                amps_for_calc = max(1.0, float(state.max_amps) * 0.8)
                volt_for_calc = 230.0

            avg_power_kw = (amps_for_calc * volt_for_calc) / 1000.0 
            hours_needed = (kwh_needed / avg_power_kw) * 1.0
            
            self._log(f"SCHEDULE CALC: amps={amps_for_calc:.1f}A, volt={volt_for_calc:.0f}V, power={avg_power_kw:.2f}kW, kwh_needed={kwh_needed:.2f}, hours={hours_needed:.2f}h") 
            
            def format_end_str(end_dt: datetime.datetime) -> str:
                end_str = end_dt.strftime("%H:%M")
                return f"{end_str} ({state.car_charge_limit}%)" if result.target_limited else end_str
            
            if state.mode == Mode.MANAGEMENT_ONLY.value:
                result.start_dt = now
                result.end_dt = now + datetime.timedelta(hours=hours_needed)
                result.start_str = "---"
                result.end_str = format_end_str(result.end_dt)
                result.is_valid = True
                if self._last_end_time != result.end_str:
                    self._log(f"SCHEDULE GESTIONE ONLY: Fine stimata ricalcolata: {result.end_str}")
                self._last_end_time = result.end_str
                return result
            
            if state.mode == Mode.MANUAL.value:
                result.start_dt = now
                result.end_dt = now + datetime.timedelta(hours=hours_needed)
                result.start_str = "ADESSO"
                result.end_str = format_end_str(result.end_dt)
                result.is_valid = True
                if self._last_end_time != result.end_str:
                    self._log(f"SCHEDULE MANUALE: Fine stimata ricalcolata: {result.end_str}")
                self._last_end_time = result.end_str
                return result
            
            dh, dm = map(int, state.dep_time.split(':'))
            dep_dt = now.replace(hour=dh, minute=dm, second=0, microsecond=0)
            if dep_dt <= now: dep_dt += datetime.timedelta(days=1)
            
            if state.chg_state == "Charging":
                result.start_dt = now
                result.start_str = "ADESSO"
                result.end_dt = now + datetime.timedelta(hours=hours_needed)
                result.end_str = format_end_str(result.end_dt)
                result.is_valid = True
                if self._last_end_time != result.end_str:
                      self._log(f"SCHEDULE SMART: In Carica -> Fine ricalcolata su ADESSO: {result.end_str}")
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
        
        # FULL VERBOSE MATH LOGS
        self._log(f"POWER BUDGET: Grid={int(state.grid_w)}W - CarPower={int(state.real_power_w)}W = HouseLoad={house_load}W")
        self._log(f"POWER BUDGET: Limit={int(state.limit_w)}W - Buffer={POWER_BUFFER_W}W - House={house_load}W = Available={available_w}W")
        self._log(f"POWER BUDGET: Available={available_w}W / Volt={voltage}V = {available_w/voltage:.1f}A -> Clamped={calc_amps}A (min={state.min_amps}, max={state.max_amps})")
        
        return available_w, calc_amps

    def _evaluate_charging_desire(self, d: TeslaDecision, state: TeslaState, now: datetime.datetime, schedule: ScheduleResult, switch_just_turned_on: bool, prev_last_plugged_at: float, plug_inserted_now: bool) -> Tuple[bool, str, str, str]:
        start_time_str = schedule.start_str
        
        if not state.is_plugged:
            display_start = start_time_str if start_time_str not in ["--:--", "ERR", "Target OK"] else "---"
            self._log(f"EVAL: Cavo scollegato -> False")
            return False, "Scollegata", "Scollegata", display_start

        if state.mode == Mode.MANAGEMENT_ONLY.value:
            is_charging = state.chg_state == "Charging"
            if self._gestione_only_overload_pause and not is_charging:
                self._log(f"EVAL: Gestione Only, in pausa overload -> True (attesa ripresa)")
                return True, "Gestione Only", "Pausa Overload (ripresa auto)", "---"
            self._log(f"EVAL: Gestione Only, chg_state={state.chg_state} -> {is_charging} (no SOC check)")
            return is_charging, "Gestione Only", "Solo Gestione Potenza", "---"

        if state.clim_on: 
            self._log(f"EVAL: Clima attivo -> True (priorita' assoluta)")
            return True, "Clima Attivo", "Clima Attivo - Ricarica Forzata", start_time_str

        if state.chg_state.lower() == "complete":
            self._log(f"EVAL: Auto segnala Complete -> False")
            return False, "Carica Completa", "Carica Completa (Auto)", "Completato"

        if state.soc >= state.target_soc:
            if state.target_soc == 100 or state.car_charge_limit < state.target_soc:
                self._log(f"EVAL: SOC {state.soc}% >= Target {state.target_soc}% but special-case (100% or auto-limit lower) -> keep until Complete")
                return True, "In Carica (Attesa Complete)", f"SOC {state.soc}% >= Target {state.target_soc}% (mantieni fino a Complete)", "ADESSO"
            self._log(f"EVAL: SOC {state.soc}% >= Target {state.target_soc}% -> False")
            return False, "Target Raggiunto", f"SOC {state.soc}% >= Target {state.target_soc}%", "Target OK"

        if state.soc >= state.car_charge_limit and state.target_soc > state.car_charge_limit:
            if state.target_soc == 100 or state.car_charge_limit < state.target_soc:
                self._log(f"EVAL: SOC {state.soc}% >= Limite Auto {state.car_charge_limit}% but special-case -> keep until Complete")
                return True, "In Carica (Attesa Complete)", f"SOC {state.soc}% >= Limite Auto {state.car_charge_limit}% (mantieni fino a Complete)", "ADESSO"
            self._log(f"EVAL: SOC {state.soc}% >= Limite Auto {state.car_charge_limit}% -> False")
            return False, "Limite Auto", f"Limite auto {state.car_charge_limit}% raggiunto", "Limite Auto"

        if self._session_active and state.chg_state == "Charging":
            self._log(f"EVAL: Sessione attiva e Charging -> True (mantieni sessione)")
            return True, "In Carica", f"Sessione attiva -> {state.target_soc}%", "ADESSO"

        if not self._session_active and state.chg_state == "Charging":
            should_recover = False
            rec_reason = ""

            if self._first_run and prev_last_plugged_at == -1:
                should_recover = True; rec_reason = "Primo avvio script"
            elif switch_just_turned_on:
                should_recover = True; rec_reason = "Switch attivato manualmente"
            elif plug_inserted_now:
                self._log(f"EVAL: Avvio ricarica subito dopo inserimento cavo -> Auto-start rilevato, non recupero sessione")
                return False, "Auto-Start Cavo", "Avvio da inserimento cavo (skip recover)", start_time_str
            elif prev_last_plugged_at and prev_last_plugged_at > 0:
                try: delta = (now.timestamp() - float(prev_last_plugged_at))
                except: delta = 9999
                if delta < PLUG_GRACE_SECONDS:
                    self._log(f"EVAL: Avvio ricarica entro {PLUG_GRACE_SECONDS}s dall'inserimento cavo ({int(delta)}s) -> Auto-start, non recover")
                    return False, "Auto-Start Cavo", f"Avvio entro {int(delta)}s dall'inserimento cavo", start_time_str
            if self._was_plugged:
                should_recover = True; rec_reason = "Ripresa/manuale (cavo già collegato)"

            if should_recover:
                self._log(f"EVAL: Recupero sessione! Motivo: {rec_reason} -> True")
                return True, "In Carica", rec_reason, start_time_str
            else:
                self._log(f"EVAL: Auto in carica ma sessione non attiva e nessun trigger valido -> Ignora")

        if state.mode == Mode.MANUAL.value:
            self._log(f"EVAL: Modo Manuale -> True")
            return True, "Manuale", f"Carica Manuale -> {state.target_soc}%", "ADESSO"
        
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
                    hours = int(wait_secs // 3600); mins = int((wait_secs % 3600) // 60)
                    self._log(f"EVAL SMART: Attesa {hours}h {mins}m -> False")
                    return False, "Attesa Orario", f"Inizio tra {hours}h {mins}m", start_time_str
                else:
                    self._log(f"EVAL SMART: Finestra passata -> False (prossimo ciclo)")
                    return False, "Attesa Orario", "Prossimo ciclo domani", start_time_str
        
        self._log(f"EVAL: Modo sconosciuto '{state.mode}' -> False")
        return False, "Modo Sconosciuto", "Modo non riconosciuto", "---"

    def _detect_events(self, state: TeslaState, d: TeslaDecision, should_charge: bool):
        now = datetime.datetime.now()
        
        # === 1. EVENTI HARDWARE (Cavo) ===
        if state.is_plugged and not self._was_plugged:
            is_recovering = state.chg_state == "Charging"
            if is_recovering: self._last_start_charge_notified = now
            
            if state.mode == Mode.MANAGEMENT_ONLY.value:
                notif_kwargs = dict(is_recovering=is_recovering,
                                    mode=state.mode, soc=state.soc, 
                                    soc_target=state.car_charge_limit,
                                    range_now=state.range_now, est_range=d.est_range_at_target)
            else:
                notif_kwargs = dict(range_now=state.range_now, est_range=d.est_range_at_target,
                                    start_time=d.start_time, end_time=d.end_time, is_recovering=is_recovering,
                                    mode=state.mode, soc=state.soc, soc_target=state.target_soc)
                if state.car_charge_limit is not None and state.car_charge_limit < state.target_soc:
                    notif_kwargs['car_limit'] = state.car_charge_limit

            self._send_notification(d, 'plugged', **notif_kwargs)
            self._session_start_wall = state.wall_energy 
            self._session_start_tesla = state.tesla_energy
            self._charge_complete_notified = False
            try:
                self._last_plugged_at = now.timestamp()
                self._log("EVENT: Inserimento cavo - imposto _last_plugged_at")
            except: pass
            if not is_recovering: self._last_start_charge_notified = None

        elif not state.is_plugged and self._was_plugged:
            self._send_notification(d, 'unplugged', session_kwh=d.session_kwh, soc=state.soc)
            self._session_active = False
            self._charge_complete_notified = False
            self._low_voltage_notified = False
            self._low_voltage_since = None
            # Reset session tracking values
            self._session_start_wall = None
            self._session_start_tesla = None
            try:
                self._last_plugged_at = 0.0
                self._log("EVENT: Cavo scollegato - reset _last_plugged_at e session stats")
            except: pass

        # === 2. UNIFIED STATE TRANSITION LOGIC ===
        current_st = state.chg_state
        prev_st = self._last_chg_state
        is_charging = current_st == "Charging"
        was_charging = prev_st == "Charging"
        is_complete = current_st == "Complete"

        # A) TRANSITION: STARTED CHARGING (Any Mode)
        if is_charging and not was_charging:
            is_resume = (d.reason == "Ripresa post-overload" or 
                         self._pending_recovery_notification or 
                         (self._session_active and state.mode != Mode.MANAGEMENT_ONLY.value))
            
            self._session_active = True
            
            # Initialize session values when charging actually starts (if not already set)
            self._session_start_wall = state.wall_energy
            self._session_start_tesla = state.tesla_energy
            self._log(f"SESSION INIT (charge start): wall={state.wall_energy:.3f} kWh, tesla={state.tesla_energy:.3f} kWh") 
        
            if is_resume:
                self._send_notification(d, 'resume_charge', 
                                        detail="Carico rientrato, ricarica ripristinata.",
                                        soc=state.soc, soc_target=state.target_soc,
                                        start_time=d.start_time, end_time=d.end_time)
                self._log(f"EVENT: Ricarica Ripristinata (Post-Overload/Resume)")
                self._pending_recovery_notification = False

            elif d.reason.startswith("Primo avvio"):
                self._send_notification(d, 'recover', 
                                        detail=d.sensor_info, soc=state.soc,
                                        end_time=d.end_time, start_time=d.sensor_start_msg,
                                        range_now=state.range_now, est_range=d.est_range_at_target_auto_limit)
                self._log(f"EVENT: Sessione Recuperata al riavvio")

            else:
                should_notify = True
                if self._last_start_charge_notified and (now - self._last_start_charge_notified).total_seconds() < NOTIFICATION_TIMES:
                    should_notify = False
                
                if should_notify:
                    target_disp = state.car_charge_limit if state.mode == Mode.MANAGEMENT_ONLY.value else state.target_soc
                    detail_msg = "Ricarica avviata (Gestione Only)" if state.mode == Mode.MANAGEMENT_ONLY.value else ""
                    
                    self._send_notification(d, 'start_charge', 
                                            soc=state.soc, soc_target=target_disp, 
                                            start_time=d.start_time, end_time=d.end_time,
                                            detail=detail_msg)
                    self._last_start_charge_notified = now
                    self._charge_complete_notified = False
                    self._log(f"EVENT: Ricarica Avviata (Standard)")

        # B) TRANSITION: STOPPED CHARGING (Not Complete)
        elif was_charging and not is_charging and not is_complete:
            if d.action == Action.STOP_CHARGE:
                if d.reason == "Overload":
                    self._send_notification(d, 'stop_overload', detail=d.sensor_info, soc=state.soc)
                    self._log(f"EVENT: Pausa per Overload (Sessione mantenuta attiva)")
                
                elif d.reason == "Stop Manuale (Switch)":
                    self._send_notification(d, 'stop_charge', msg="Stop Manuale da Switch HA", soc=state.soc)
                    self._session_active = False
                    self._session_start_wall = None
                    self._session_start_tesla = None

                elif d.reason == "Auto-Start Cavo":
                    stop_delta = 0 
                    if "entro" in d.sensor_info: 
                        try: stop_delta = int(d.sensor_info.split("entro ")[1].split("s")[0])
                        except: pass
                    self._send_notification(d, 'auto_start_blocked', stop_delta=stop_delta)

                elif d.reason != "Target Raggiunto":
                    self._send_notification(d, 'stop_charge', detail="Carica fermata dal sistema", soc=state.soc)
                    self._session_active = False
                    self._session_start_wall = None
                    self._session_start_tesla = None
                    self._log(f"SESSION RESET: Carica fermata dal sistema")

            else:
                self._send_notification(d, 'stop_charge', 
                                        msg="Ricarica fermata dall'auto (Manual/App)", 
                                        soc=state.soc, session_kwh=d.session_kwh)
                self._session_active = False
                self._session_start_wall = None
                self._session_start_tesla = None
                self._log(f"STOP UTENTE: Ricarica fermata dall'auto (Mode: {state.mode}) -> Reset Sessione e Stats")

        # C) TRANSITION: COMPLETE
        is_target_stop = (d.reason == "Target Raggiunto" and is_charging)
        
        if (is_complete or is_target_stop) and not self._charge_complete_notified:
             self._send_notification(d, 'charge_complete', soc=state.soc, range_now=state.range_now, session_kwh=d.session_kwh, session_eff=d.session_eff)
             self._charge_complete_notified = True
             self._session_active = False
             # Reset session values so next charge starts fresh (even if cable stays connected)
             self._session_start_wall = None
             self._session_start_tesla = None
             self._log(f"EVENT: Ricarica Completata (Reason: {d.reason}, State: {current_st}) -> Session Stats Reset")

        # === 3. EVENTI SPECIALI ===
        
        if d.reason == "In Carica (Attesa Complete)":
            if not self._waiting_complete_notified:
                self._send_notification(d, 'waiting_complete', 
                                        detail="Target raggiunto (o limite auto), attesa bilanciamento/stop auto.",
                                        soc=state.soc, soc_target=state.target_soc)
                self._waiting_complete_notified = True
        else:
            self._waiting_complete_notified = False

        if is_charging and d.amps_cmd and state.real_amps > 0:
            if (d.amps_cmd - state.real_amps) >= 1:
                if self._low_voltage_since is None:
                    self._low_voltage_since = now
                    self._log(f"VOLTAGE: Rilevata differenza corrente ({d.amps_cmd}A vs {state.real_amps}A) - avvio timer 30s")
                else:
                    elapsed = (now - self._low_voltage_since).total_seconds()
                    if elapsed >= self._low_voltage_threshold_secs and not self._low_voltage_notified:
                        self._send_notification(d, 'voltage_problem', target_amp=d.amps_cmd, real_amps=int(state.real_amps), volt=state.volt)
                        self._low_voltage_notified = True
                        self._log(f"WARNING: Corrente limitata per oltre 30s! Richiesti {d.amps_cmd}A, Reali {state.real_amps}A")
            else:
                if self._low_voltage_since is not None:
                    self._log(f"VOLTAGE: Differenza rientrata - reset timer")
                self._low_voltage_since = None
                self._low_voltage_notified = False
        elif not is_charging:
            self._low_voltage_since = None
            self._low_voltage_notified = False

        if is_charging and state.is_plugged:
            current_milestone = (state.soc // 10) * 10
            
            if self._last_milestone_soc == 0:
                self._last_milestone_soc = current_milestone
                self._last_milestone_time = now
                self._last_milestone_kwh = d.session_kwh
            
            elif current_milestone > self._last_milestone_soc:
                if self._last_milestone_time:
                    delta_secs = (now - self._last_milestone_time).total_seconds()
                    mins = int(delta_secs // 60); secs = int(delta_secs % 60)
                    time_str = f"{mins}m {secs}s"
                else: time_str = "N/A"
                
                delta_kwh = d.session_kwh - self._last_milestone_kwh
                
                if self._session_start_wall is not None and self._session_start_tesla is not None:
                    delta_wall = max(0, state.wall_energy - self._session_start_wall)
                    delta_tesla = max(0, state.tesla_energy - self._session_start_tesla)
                    step_eff = (delta_tesla / delta_wall * 100.0) if delta_wall > 0.01 else 0.0
                else: step_eff = d.session_eff
                
                self._log(f"MILESTONE: Raggiunto {current_milestone}%! Tempo: {time_str}, kWh: {delta_kwh:.2f}, Eff: {step_eff:.1f}%")
                self._send_notification(d, 'soc_milestone', soc=state.soc, range_now=state.range_now, milestone_time=time_str, milestone_kwh=delta_kwh, session_eff=step_eff)
                
                self._last_milestone_soc = current_milestone
                self._last_milestone_time = now
                self._last_milestone_kwh = d.session_kwh
        else:
            if self._last_milestone_soc != 0:
                self._log(f"MILESTONE: Reset (non in carica)")
                self._last_milestone_soc = 0
                self._last_milestone_time = None
                self._last_milestone_kwh = 0.0

        self._was_plugged = state.is_plugged

    def decide(self, state: TeslaState) -> TeslaDecision:
        d = TeslaDecision()
        self._clear_logs() # Start with fresh buffer
        now = datetime.datetime.now()
        
        switch_just_turned_on = state.ha_switch_on and not self._was_switch_on
        if switch_just_turned_on: self._log("INPUT: Switch attivato manualmente (OFF->ON)")
        
        self._log("="*30)
        self._log(f"INPUT: Grid={int(state.grid_w)}W | CarPower={int(state.real_power_w)}W | SOC={state.soc}%")

        # --- DATA GUARD: Validate Sensors ---
        # Checks if sensor power (-1W) contradicts Amp*Volt calculation
        # If true, it PATCHES state.real_power_w to avoid "ghost" house load
        data_fault_detected = self._validate_sensor_data(state, d)

        d.available_w, d.calc_amps = self._calculate_power_budget(state)
        schedule = self._calculate_schedule(state)
        
        d.start_time = schedule.start_str
        d.end_time = schedule.end_str
        d.est_range_at_target = int((state.range_now / state.soc) * state.target_soc) if state.soc > 0 else 0
        d.est_range_at_target_auto_limit = int((state.range_now / state.soc) * state.car_charge_limit) if state.soc > 0 else 0

        # Used to detect state changes for logging
        prev_chg_state = self._last_chg_state

        # --- 1. GESTIONE UTENTE (Switch OFF) ---
        if self._session_active and self._was_switch_on and not state.ha_switch_on:
            self._log("STOP UTENTE: Switch HA spento manualmente")
            d.status = "Stop Utente"
            d.sensor_info = "Stop manuale (switch)"
            d.reason = "Stop Manuale (Switch)"
            d.action = Action.STOP_CHARGE
            d.switch_cmd = False
            
            self._detect_events(state, d, False) 
            
            self._was_switch_on = state.ha_switch_on
            self._last_chg_state = state.chg_state
            self._first_run = False 
            
            # Flush logs on action
            if d.action != Action.NONE: self._flush_logs()
            return d

        self._was_switch_on = state.ha_switch_on
        
        # --- 2. SISTEMA OFF ---
        if state.mode == Mode.OFF.value:
            d.status = "Sistema OFF"
            d.sensor_info = "Sistema Spento"
            d.sensor_start_msg = "OFF"
            d.action = Action.NONE
            d.color = "gray"
            self._log("SISTEMA OFF: Nessun comando inviato all'auto")
            self._update_session_stats(state, d)
            self._first_run = False
            self._was_plugged = state.is_plugged
            self._last_chg_state = state.chg_state 
            
            # Flush only if mode just changed or error
            if prev_chg_state != state.chg_state or data_fault_detected: self._flush_logs()
            return d

        plug_inserted_now = state.is_plugged and not self._was_plugged
        if plug_inserted_now:
            try: 
                self._last_plugged_at = now.timestamp()
                self._log("INPUT: Inserimento cavo rilevato - aggiornato _last_plugged_at")
            except: pass
        elif not state.is_plugged and self._was_plugged:
            try: 
                self._last_plugged_at = 0.0
                self._log("INPUT: Cavo scollegato - reset _last_plugged_at")
            except: pass

        # --- 3. VALUTAZIONE ---
        should, reason, info, start_msg = self._evaluate_charging_desire(d, state, now, schedule, switch_just_turned_on, self._last_plugged_at, plug_inserted_now)
        
        d.reason = reason
        d.sensor_info = info
        d.sensor_start_msg = start_msg
        
        self._update_session_stats(state, d)

        # --- 4. GESTIONE OVERLOAD ---
        if should and d.calc_amps < state.min_amps:
            d.status = "OVERLOAD"
            d.reason = "Overload"
            d.sensor_info = f"Sovraccarico Rete (disp. {d.available_w}W)"
            d.action = Action.STOP_CHARGE
            d.switch_cmd = False
            d.amps_cmd = state.min_amps
            d.color = "red"
            self._grid_stable_since = None
            if state.mode == Mode.MANAGEMENT_ONLY.value:
                self._gestione_only_overload_pause = True
                self._log("GESTIONE ONLY: Pausa per overload (riprenderà automaticamente)")
            self._first_run = False
            
            self._detect_events(state, d, should)
            self._last_chg_state = state.chg_state 
            
            # Action taken (Stop) -> Flush
            if d.action != Action.NONE or data_fault_detected: self._flush_logs()
            return d
        
        # --- 4b. GESTIONE ONLY: RIPRESA POST-OVERLOAD ---
        if state.mode == Mode.MANAGEMENT_ONLY.value and self._gestione_only_overload_pause:
            if d.calc_amps >= state.min_amps:
                self._log("GESTIONE ONLY: Overload rientrato - verifica stabilità rete")
                
                is_charging = state.chg_state == "Charging"
                if not is_charging:
                    if self._grid_stable_since is None:
                        self._grid_stable_since = now
                        d.status = "Check Rete..."
                        d.sensor_info = f"Attesa stabilità ({STABLE_GRID_WAIT}s)..."
                        d.color = "orange"
                        self._first_run = False
                        
                        self._detect_events(state, d, True)
                        self._last_chg_state = state.chg_state 
                        # Waiting logic -> flush if error or status changed significantly
                        if data_fault_detected: self._flush_logs()
                        return d
                    
                    elapsed = (now - self._grid_stable_since).total_seconds()
                    if elapsed < STABLE_GRID_WAIT:
                        remain = int(STABLE_GRID_WAIT - elapsed)
                        d.status = f"Rete Stabile ({remain}s)"
                        d.sensor_info = f"Ripresa tra {remain}s..."
                        d.color = "orange"
                        self._first_run = False
                        
                        self._detect_events(state, d, True)
                        self._last_chg_state = state.chg_state 
                        if data_fault_detected: self._flush_logs()
                        return d
                
                self._log("GESTIONE ONLY: Rete stabile - ripresa ricarica")
                self._gestione_only_overload_pause = False
                self._grid_stable_since = None
                
                if not is_charging:
                    d.action = Action.START_CHARGE
                    d.switch_cmd = True
                    d.amps_cmd = max(state.min_amps, min(d.calc_amps, state.max_amps))
                    d.status = f"Ripresa @ {d.amps_cmd}A"
                    d.sensor_info = "Ripresa post-overload"
                    d.reason = "Ripresa post-overload"
                    d.color = "green"
                    
                    self._pending_recovery_notification = True
                    
                    self._first_run = False
                    self._detect_events(state, d, True)
                    self._last_chg_state = state.chg_state
                    
                    # Action taken -> Flush
                    self._flush_logs()
                    return d

        # --- 5. STANDBY / STOP ---
        if not should:
            d.status = f"Standby"
            d.color = "blue"
            if not state.is_plugged:
                d.action = Action.NONE
                self._log("STANDBY: Cavo scollegato - nessun comando inviato")
            elif state.mode == Mode.MANAGEMENT_ONLY.value:
                d.action = Action.NONE
                self._log("GESTIONE ONLY: Non interrompo la ricarica")
            elif state.chg_state == "Charging" and not state.clim_on:
                d.action = Action.STOP_CHARGE
                d.switch_cmd = False
            
            self._first_run = False
            
            self._detect_events(state, d, should)
            self._last_chg_state = state.chg_state 
            
            # Action taken (Stop) OR Error -> Flush
            if d.action != Action.NONE or data_fault_detected: self._flush_logs()
            return d

        # --- 6. PRONTEZZA AUTO ---
        is_ready = self._ensure_car_readiness(state, d, now)
        if not is_ready:
            self._first_run = False
            self._detect_events(state, d, should)
            self._last_chg_state = state.chg_state 
            if d.action != Action.NONE or data_fault_detected: self._flush_logs()
            return d

        # --- 7. STABILITA' RETE ---
        is_charging = state.chg_state == "Charging"
        if not is_charging and not state.clim_on:
            if self._grid_stable_since is None:
                self._grid_stable_since = now
                d.status = "Check Rete..."
                d.sensor_info = f"Attesa stabilità ({STABLE_GRID_WAIT}s)..."
                d.color = "orange"
                self._first_run = False
                
                self._detect_events(state, d, should)
                self._last_chg_state = state.chg_state 
                if data_fault_detected: self._flush_logs()
                return d
            
            elapsed = (now - self._grid_stable_since).total_seconds()
            if elapsed < STABLE_GRID_WAIT:
                remain = int(STABLE_GRID_WAIT - elapsed)
                d.status = f"Rete Stabile ({remain}s)"
                d.sensor_info = f"Avvio tra {remain}s..."
                d.color = "orange"
                self._first_run = False
                
                self._detect_events(state, d, should)
                self._last_chg_state = state.chg_state 
                if data_fault_detected: self._flush_logs()
                return d
        
        if is_charging: self._grid_stable_since = None 

        # --- 8. ATTIVAZIONE / REGOLAZIONE ---
        raw_target_amps = max(state.min_amps, min(d.calc_amps, state.max_amps))
        
        if not is_charging and d.action == Action.START_CHARGE:
             self._last_cmd_amps = float(state.min_amps)
        
        final_amps = float(raw_target_amps)
        
        if raw_target_amps > self._last_cmd_amps:
            new_val = self._last_cmd_amps + AMPS_RAMP_UP_STEP
            final_amps = min(float(raw_target_amps), new_val)
            if int(final_amps) > int(self._last_cmd_amps):
                 self._log(f"RAMP UP: Increasing {self._last_cmd_amps:.1f}A -> {final_amps:.1f}A (Target {raw_target_amps}A)")
                 
        elif raw_target_amps < self._last_cmd_amps:
            final_amps = float(raw_target_amps)
            self._log(f"RAMP DOWN: Instant cut {self._last_cmd_amps:.1f}A -> {final_amps:.1f}A")
            
        self._last_cmd_amps = final_amps
        target_amps = int(final_amps)
        
        est_kw = (target_amps * state.volt) / 1000.0
        d.status = f"Carica @ {target_amps}A ({est_kw:.1f} kW)"
        
        if is_charging and state.real_amps > 0:
            diff = target_amps - state.real_amps
            if diff >= 3 and raw_target_amps == target_amps: 
                 d.status = f"⚠️ Limitata ({state.real_amps:.0f}/{target_amps}A)"

        d.switch_cmd = True
        d.color = "green"
        
        if not is_charging:
             d.action = Action.START_CHARGE
             d.amps_cmd = state.min_amps 
        elif state.current_amps != target_amps:
             d.action = Action.SET_AMPS
             d.amps_cmd = target_amps
        else:
             d.action = Action.NONE
             d.amps_cmd = target_amps
        
        if state.chg_state == "Charging":
            d.sensor_info = f"Target: {state.target_soc}% • Fine: {d.end_time}"

        self._first_run = False
        
        self._detect_events(state, d, should)
        self._last_chg_state = state.chg_state
        
        # FINAL LOG FLUSH LOGIC:
        # Flush if: 
        # 1. Action is NOT None (We are doing something)
        # 2. Critical Data Fault detected (Bad sensor)
        # 3. State changed significantly (e.g. Charging status changed)
        if d.action != Action.NONE or data_fault_detected or prev_chg_state != state.chg_state:
            self._flush_logs()
        else:
            # Clear logs if silent cycle to prevent memory leak (though list is small)
            self._clear_logs()
            
        return d