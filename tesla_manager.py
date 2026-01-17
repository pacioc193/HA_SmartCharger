import tesla_brain as tb 
import hassapi as hass
import datetime
import traceback
import re

class TeslaLoadManager(hass.Hass):

    def initialize(self):
        self._safe_log("==================================================")
        self._safe_log("SYSTEM: Steve Tesla Manager 11.3 (Live Check) ONLINE")
        
        # Inizializzazione Brain prima del check per permettere il callback di log
        self.brain = tb.TeslaBrain(log_callback=self._safe_log)
        
        # 1. SANITY CHECK: Verifica apps.yaml e mostra i VALORI REALI
        if not self._run_sanity_check():
            self._safe_log("!!! FATAL: Sanity check fallito. Controlla apps.yaml. !!!")
            return

        # Loop ogni 10 secondi
        self.run_every(self.loop_control, "now", 10)

    def _safe_log(self, msg):
        """Rimuove caratteri speciali solo per i log di AppDaemon."""
        clean_msg = re.sub(r'[^\x00-\x7F]+', ' ', str(msg))
        self.log(clean_msg)

    def _run_sanity_check(self):
        """Verifica apps.yaml e stampa i valori attuali delle entità."""
        required_keys = [
            "mode_selector", "soc_setpoint_helper", "departure_time_helper",
            "battery_capacity_helper", "power_limit_helper", "min_amps_helper",
            "max_amps_helper", "tesla_power_entity", "grid_power_entity",
            "wall_energy_entity", "voltage_entity", "tesla_state_entity",
            "tesla_soc_entity", "cable_entity", "tesla_energy_added_entity",
            "tesla_charge_limit_entity", "tesla_climate_entity", "tesla_range_entity",
            "tesla_charging_state_entity", "charger_switch", "tesla_amps_entity",
            "wake_up_button", "sensor_algorithm_state", "sensor_inizio_consigliato",
            "sensor_fine_carica", "sensor_info_display", "sensor_range_at_target","tesla_amps_actual_entity"
        ]
        
        self._safe_log("--- ANALISI CONFIGURAZIONE E VALORI REALI ---")
        all_ok = True
        
        for key in required_keys:
            entity_id = self.args.get(key)
            if not entity_id:
                self._safe_log(f"ERRORE: {key} non definito in apps.yaml")
                all_ok = False
                continue
            
            # Recupero valore live
            current_val = self.get_state(entity_id)
            self._safe_log(f"CHECK: {key} -> {entity_id} | VALORE: {current_val}")

        if not all_ok: return False

        # Verifica compatibilità finale con TeslaState
        try:
            ts = self._get_current_state()
            self._safe_log("--- COMPATIBILITA TESLA_BRAIN ---")
            self._safe_log(f"Dato Clima (Booleano): {ts.clim_on}")
            self._safe_log(f"Dato SOC (Intero): {ts.soc}")
            self._safe_log(f"Dato Modo (Stringa): {ts.mode}")
        except Exception as e:
            self._safe_log(f"ERRORE COMPATIBILITA: {str(e)}")
            return False
            
        self._safe_log("SANITY CHECK COMPLETATO: Dati pronti per il Brain.")
        return True

    def loop_control(self, kwargs):
        try:
            state = self._get_current_state()
            decision = self.brain.decide(state)
            
            self._execute_decision(decision, state)
            self._update_ha_sensors(decision)
            self._process_notifications(decision)

        except Exception:
            self._safe_log("!!! ERRORE CRITICO NEL LOOP !!!")
            self._safe_log(traceback.format_exc())

    def _get_current_state(self) -> tb.TeslaState:
        """Estrae i dati da HA garantendo i tipi corretti per TeslaBrain."""
        
        # Helper interno per gestire conversioni sicure a float
        def _get_f(key, default=0.0):
            entity_id = self.args.get(key)
            if not entity_id:
                return default
            val = self.get_state(entity_id)
            try:
                # Se vale None, "unavailable" o "unknown", ritorna default
                return float(val) if val not in [None, "unavailable", "unknown"] else default
            except: 
                return default

        # Logica specifica per Clima (True se acceso, False se spento/indisponibile)
        clim_state = self.get_state(self.args["tesla_climate_entity"])
        is_clim_on = clim_state not in [None, "off", "unavailable", "unknown"]

        # Costruzione dell'oggetto stato completo
        return tb.TeslaState(
            mode=str(self.get_state(self.args["mode_selector"]) or "Off"),
            target_soc=int(_get_f("soc_setpoint_helper", 80)),
            dep_time=str(self.get_state(self.args["departure_time_helper"]) or "07:00")[:5],
            
            battery_capacity=int(_get_f("battery_capacity_helper", 60)),
            limit_w=int(_get_f("power_limit_helper", 4500)),
            min_amps=int(_get_f("min_amps_helper", 5)),
            max_amps=int(_get_f("max_amps_helper", 16)),
            
            grid_w=_get_f("grid_power_entity"),
            volt=_get_f("voltage_entity", 230.0),
            
            wall_energy=_get_f("wall_energy_entity"),
            tesla_energy=_get_f("tesla_energy_added_entity"),
            
            range_now=int(_get_f("tesla_range_entity")),
            api_state=str(self.get_state(self.args["tesla_state_entity"]) or "unknown"),
            chg_state=str(self.get_state(self.args["tesla_charging_state_entity"]) or "Unknown"),
            soc=int(_get_f("tesla_soc_entity", 0)),
            
            is_plugged=str(self.get_state(self.args["cable_entity"])).lower() in ["on", "true", "connected"],
            clim_on=is_clim_on,
            real_power_w=_get_f("tesla_power_entity"),
            
            # === MODIFICHE CHIAVE ===
            # 1. current_amps: legge il 'number' (slider) di HA -> quello che VOGLIAMO
            current_amps=int(_get_f("tesla_amps_entity")),
            
            # 2. real_amps: legge il 'sensor' reale dell'auto -> quello che ABBIAMO
            #    (Assicurati di aver aggiunto 'tesla_amps_actual_entity' in apps.yaml)
            real_amps=_get_f("tesla_amps_actual_entity"),
            # ========================

            car_charge_limit=int(_get_f("tesla_charge_limit_entity", 100)),
            ha_switch_on=(self.get_state(self.args["charger_switch"]) == "on")
        )

    def _execute_decision(self, d: tb.TeslaDecision, s: tb.TeslaState):
        # Wake up
        if d.wake_cmd:
            self._safe_log(f">>> WAKE UP: Invio comando")
            self.call_service("button/press", entity_id=self.args["wake_up_button"])
            return  # Non fare altro dopo wake
        
        # Controllo Switch
        if d.switch_cmd is not None:
            current_switch = self.get_state(self.args["charger_switch"]) == "on"
            if d.switch_cmd and not current_switch:
                self._safe_log(f">>> SWITCH ON")
                self.call_service("switch/turn_on", entity_id=self.args["charger_switch"])
            elif not d.switch_cmd and current_switch:
                self._safe_log(f">>> SWITCH OFF")
                self.call_service("switch/turn_off", entity_id=self.args["charger_switch"])
        
        # Imposta Ampere SOLO se l'azione è SET_AMPS o START_CHARGE
        if d.action in [tb.Action.SET_AMPS, tb.Action.START_CHARGE] and d.amps_cmd is not None:
            self._safe_log(f">>> SET AMPS: {d.amps_cmd}A")
            self.call_service("number/set_value", 
                              entity_id=self.args["tesla_amps_entity"],
                              value=d.amps_cmd)

    def _update_ha_sensors(self, d: tb.TeslaDecision):
        self.set_state(self.args["sensor_algorithm_state"], state=d.status, attributes={"reason": d.reason})
        self.set_state(self.args["sensor_info_display"], state=d.sensor_info)
        self.set_state(self.args["sensor_inizio_consigliato"], state=d.sensor_start_msg)
        self.set_state(self.args["sensor_fine_carica"], state=d.end_time)
        self.set_state(self.args["sensor_range_at_target"], state=str(d.est_range_at_target))
        
        if "sensor_session_energy" in self.args:
            self.set_state(self.args["sensor_session_energy"], state=f"{d.session_kwh:.2f}")
        if "sensor_session_efficiency" in self.args:
            self.set_state(self.args["sensor_session_efficiency"], state=f"{d.session_eff:.1f}")

    def _process_notifications(self, d: tb.TeslaDecision):
        notify_service = self.args.get("notify_service")
        if notify_service:
            for title, message in d.notifications:
                # call_service vuole "domain/service", NON "domain.service"
                self.call_service(notify_service, title=title, message=message)