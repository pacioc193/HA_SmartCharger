"""
Tesla Load Manager - Simulator UI v5.3
Fix: Removed redundant timestamp in Telegram panel
"""
import tkinter as tk
from tkinter import ttk, scrolledtext
import datetime
import pyautogui
from screeninfo import get_monitors

from tesla_brain import TeslaBrain, TeslaState, TeslaDecision, Action, Mode, POWER_BUFFER_W

class TeslaSimApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Tesla Manager Simulator v5.3 - Clean UX")
        self.geometry("1400x1050") 
        self._center_window()
        
        self.brain = TeslaBrain(log_callback=self._log_capture)
        self.log_buffer = []
        self.inputs = {}
        # auto-loop control
        self.auto_loop_enabled = True
        self._after_id = None
        
        self._build_ui()
        self.start_auto_loop()

    def _center_window(self):
        try:
            mouse_x, mouse_y = pyautogui.position()
            monitors = get_monitors()
            for m in monitors:
                if m.x <= mouse_x < m.x + m.width and m.y <= mouse_y < m.y + m.height:
                    w, h = 1500, 600
                    x = m.x + (m.width - w) // 2
                    y = m.y + (m.height - h) // 2
                    self.geometry(f"{w}x{h}+{x}+{y}")
                    return
        except: pass

    def _log_capture(self, msg: str):
        self.log_buffer.append(msg)

    def _build_ui(self):
        style = ttk.Style()
        style.configure("Bold.TLabel", font=("Segoe UI", 10, "bold"))
        style.configure("Sensor.TLabel", font=("Consolas", 10), foreground="#333", background="#e8e8e8")
        style.configure("SensorVal.TLabel", font=("Consolas", 11, "bold"), foreground="#0066cc", background="#e8e8e8")
        
        # Main horizontal split: three columns (left: inputs, middle: output, right: logs)
        main = ttk.PanedWindow(self, orient=tk.HORIZONTAL)
        main.pack(fill=tk.BOTH, expand=1, padx=10, pady=10)

        # Left column: inputs (20%)
        left_col = ttk.PanedWindow(main, orient=tk.VERTICAL)
        main.add(left_col, weight=2)
        self._build_inputs(left_col)

        # Middle column: system output / visualization (20%)
        mid_col = ttk.PanedWindow(main, orient=tk.VERTICAL)
        main.add(mid_col, weight=2)
        self._build_outputs(mid_col)

        # Right column: telegram + logs stacked (60%)
        right_col = ttk.PanedWindow(main, orient=tk.VERTICAL)
        main.add(right_col, weight=6)

        tele_frame = ttk.LabelFrame(right_col, text=" ✈️ NOTIFICHE TELEGRAM (Simulate) ")
        right_col.add(tele_frame, weight=1)
        self.tele_widget = scrolledtext.ScrolledText(
            tele_frame, height=18, state='disabled', font=("Segoe UI Emoji", 10), bg="#e1f5fe", padx=10, pady=5
        )
        self.tele_widget.pack(fill=tk.BOTH, expand=1)

        log_frame = ttk.LabelFrame(right_col, text=" 📜 System Logs ")
        right_col.add(log_frame, weight=1)
        self.log_widget = scrolledtext.ScrolledText(
            log_frame, height=18, state='disabled', font=("Consolas", 9), bg="#fdfdfd"
        )
        self.log_widget.pack(fill=tk.BOTH, expand=1)

    def _build_inputs(self, parent):
        frame = ttk.LabelFrame(parent, text=" 🎛️ INPUT SENSORI ", padding=10)
        parent.add(frame, weight=1)
        r = 0
        
        ttk.Label(frame, text="CONFIGURAZIONE", style="Bold.TLabel").grid(row=r, column=0, sticky="w"); r+=1
        self._add_combo(frame, "mode", "Modalità", [m.value for m in Mode], r, 0); r+=1
        self._add_slider(frame, "limit_w", "Limite Contatore (W)", 3000, 6500, 4500, r); r+=1
        self._add_slider(frame, "target_soc", "Target HA SOC %", 50, 100, 80, r); r+=1
        self._add_slider(frame, "car_charge_limit", "Limite Interno Auto %", 50, 100, 100, r); r+=1
        
        tom = (datetime.datetime.now() + datetime.timedelta(days=1)).replace(hour=7, minute=0)
        self._add_entry(frame, "dep_time", "Partenza (HH:MM)", tom.strftime("%H:%M"), r); r+=1
        
        ttk.Separator(frame).grid(row=r, column=0, columnspan=3, sticky="ew", pady=10); r+=1
        
        ttk.Label(frame, text="CARICHI & RETE", style="Bold.TLabel").grid(row=r, column=0, sticky="w"); r+=1
        self._add_slider(frame, "house_load_w", "Carico Casa (W)", 0, 7000, 500, r); r+=1
        self._add_entry(frame, "volt", "Voltaggio (V)", "230", r); r+=1
        self.lbl_grid_sim = tk.Label(frame, text="Rete: -- W", font=("Consolas", 10, "bold"), fg="#d35400")
        self.lbl_grid_sim.grid(row=r, column=0, columnspan=3, pady=5); r+=1
        
        ttk.Separator(frame).grid(row=r, column=0, columnspan=3, sticky="ew", pady=10); r+=1
        
        ttk.Label(frame, text="TESLA STATE", style="Bold.TLabel").grid(row=r, column=0, sticky="w"); r+=1
        self._add_combo(frame, "api_state", "Stato API", ["online", "asleep", "offline"], r); r+=1
        self._add_combo(frame, "chg_state", "Stato Carica", ["Stopped", "Charging", "Complete"], r); r+=1
        self._add_slider(frame, "soc", "SOC %", 0, 100, 50, r); r+=1
        self._add_slider(frame, "range_now", "Range (km)", 0, 500, 200, r); r+=1 
        # Real amps reported by the car (actual measured amps)
        self._add_slider(frame, "real_amps", "Real Amps (auto)", 0, 16, 0, r); r+=1

        self.lbl_car_sim = tk.Label(frame, text="Auto: 0W (0A)", font=("Consolas", 10), fg="#27ae60")
        self.lbl_car_sim.grid(row=r, column=0, columnspan=3); r+=1

        sim_frame = ttk.LabelFrame(frame, text=" 📱 App Tesla ", padding=5)
        sim_frame.grid(row=r, column=0, columnspan=3, pady=10, sticky="ew")
        ttk.Button(sim_frame, text="▶ START", command=self.sim_user_start).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=2)
        ttk.Button(sim_frame, text="⏹ STOP", command=self.sim_user_stop).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=2)

        cb_frame = ttk.Frame(frame)
        cb_frame.grid(row=r+1, column=0, columnspan=3, pady=5)
        self.inputs["is_plugged"] = tk.BooleanVar(value=True)
        self.inputs["clim_on"] = tk.BooleanVar(value=False)
        # HA switch state (simulazione dello switch in Home Assistant)
        self.inputs["ha_switch_on"] = tk.BooleanVar(value=False)
        ttk.Checkbutton(cb_frame, text="🔌 Cavo", variable=self.inputs["is_plugged"]).pack(side=tk.LEFT, padx=5)
        ttk.Checkbutton(cb_frame, text="❄️ Clima", variable=self.inputs["clim_on"]).pack(side=tk.LEFT, padx=5)
        ttk.Checkbutton(cb_frame, text="🔁 Switch HA", variable=self.inputs["ha_switch_on"]).pack(side=tk.LEFT, padx=5)

        self.inputs["current_amps"] = tk.IntVar(value=0)
        self.inputs["real_power_w"] = tk.DoubleVar(value=0)
        self.inputs["grid_w"] = tk.DoubleVar(value=0)
        self.inputs["min_amps"] = tk.IntVar(value=5)
        self.inputs["max_amps"] = tk.IntVar(value=16)
        self.inputs["battery_capacity"] = tk.IntVar(value=60)
        self.inputs["wall_energy"] = tk.DoubleVar(value=1000.0)
        self.inputs["tesla_energy"] = tk.DoubleVar(value=5000.0)

        # Note: `real_amps` is created by _add_slider above and stored in self.inputs
    def _build_outputs(self, parent):
        frame = ttk.LabelFrame(parent, text=" 🚀 SYSTEM OUTPUT ", padding=15)
        parent.add(frame, weight=1)
        
        self.lbl_action_box = tk.Label(frame, text="--", font=("Arial Black", 16), bg="#f0f0f0", fg="#ccc", height=2)
        self.lbl_action_box.pack(fill=tk.X, pady=(0, 10))
        self.lbl_status = tk.Label(frame, text="Status", font=("Segoe UI", 14, "bold"), fg="blue")
        self.lbl_status.pack()
        self.lbl_reason = tk.Label(frame, text="Reason", font=("Segoe UI", 11), fg="#666")
        self.lbl_reason.pack(pady=(0, 10))

        sensor_frame = ttk.LabelFrame(frame, text=" 🔍 LEGACY HA SENSORS ", padding=10)
        sensor_frame.pack(fill=tk.BOTH, pady=10, expand=True)
        
        self.sensors_ui = {}
        s_list = [
            ("sensor_inizio_consigliato", "Inizio Consigliato"),
            ("sensor_info_display", "Info Display"),
            ("sensor_fine_carica", "Fine Carica Stimata"),
            ("sensor_range_at_target", "Range @ Target"),
            ("sensor_session_energy", "Session Energy (kWh)"),
            ("sensor_session_efficiency", "Session Efficiency (%)")
        ]
        
        for i, (key, label) in enumerate(s_list):
            f = ttk.Frame(sensor_frame, style="Sensor.TFrame", padding=2)
            f.grid(row=i//2, column=i%2, sticky="ew", padx=5, pady=2)
            sensor_frame.columnconfigure(0, weight=1)
            sensor_frame.columnconfigure(1, weight=1)
            ttk.Label(f, text=label, anchor="w", style="Sensor.TLabel").pack(side=tk.TOP, anchor="w")
            lbl_val = ttk.Label(f, text="--", style="SensorVal.TLabel")
            lbl_val.pack(side=tk.TOP, anchor="w")
            self.sensors_ui[key] = lbl_val

        budget_frame = ttk.LabelFrame(frame, text=" 📊 Budget ", padding=5)
        budget_frame.pack(fill=tk.X, pady=5)
        self.lbl_budget_text = tk.Label(budget_frame, text="--", font=("Consolas", 10))
        self.lbl_budget_text.pack()

        c_frame = ttk.Frame(frame)
        c_frame.pack(fill=tk.X, pady=10)
        self.lbl_switch = tk.Label(c_frame, text="SWITCH: --", font=("Consolas", 12, "bold"))
        self.lbl_switch.pack(side=tk.LEFT, expand=True)
        self.lbl_amps = tk.Label(c_frame, text="AMPS: --", font=("Consolas", 12, "bold"))
        self.lbl_amps.pack(side=tk.LEFT, expand=True)
        
        btn_frame = ttk.Frame(frame)
        btn_frame.pack(side=tk.BOTTOM, fill=tk.X)
        ttk.Button(btn_frame, text="▶ FORZA CICLO", command=self.run_logic).pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.btn_toggle_auto = ttk.Button(btn_frame, text="⏸ STOP AUTO", command=self.toggle_auto_loop)
        self.btn_toggle_auto.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(6,0))

    def _calculate_simulation_physics(self):
        house_w = float(self.inputs["house_load_w"].get())
        volts = float(self.inputs["volt"].get())
        current_amps = self.inputs["current_amps"].get()
        chg_state = self.inputs["chg_state"].get()
        clim_on = self.inputs["clim_on"].get()
        
        car_w = 0.0
        if chg_state == "Charging":
            car_w = current_amps * volts
            self.inputs["wall_energy"].set(self.inputs["wall_energy"].get() + (car_w/1000/1800))
            self.inputs["tesla_energy"].set(self.inputs["tesla_energy"].get() + (car_w*0.9/1000/1800))
        elif clim_on: car_w = 1000.0
            
        self.inputs["real_power_w"].set(car_w)
        total_grid_w = house_w + car_w
        self.inputs["grid_w"].set(total_grid_w)
        
        self.lbl_grid_sim.config(text=f"Rete: {total_grid_w:.0f} W")
        self.lbl_car_sim.config(text=f"Auto: {car_w:.0f} W ({current_amps}A)")

    def _collect_state(self) -> TeslaState:
        self._calculate_simulation_physics()
        return TeslaState(
            mode=self.inputs["mode"].get(),
            target_soc=int(self.inputs["target_soc"].get()),
            dep_time=self.inputs["dep_time"].get(),
            battery_capacity=self.inputs["battery_capacity"].get(),
            limit_w=int(self.inputs["limit_w"].get()),
            min_amps=self.inputs["min_amps"].get(),
            max_amps=self.inputs["max_amps"].get(),
            grid_w=float(self.inputs["grid_w"].get()), 
            real_power_w=float(self.inputs["real_power_w"].get()),
            current_amps=int(self.inputs["current_amps"].get()),
            volt=float(self.inputs["volt"].get()),
            wall_energy=self.inputs["wall_energy"].get(),
            tesla_energy=self.inputs["tesla_energy"].get(),
            range_now=int(self.inputs["range_now"].get()),
            api_state=self.inputs["api_state"].get(),
            chg_state=self.inputs["chg_state"].get(),
            soc=int(self.inputs["soc"].get()),
            is_plugged=self.inputs["is_plugged"].get(),
            clim_on=self.inputs["clim_on"].get(),
            real_amps=float(self.inputs.get("real_amps", 0).get() if hasattr(self.inputs.get("real_amps"), "get") else 0.0),
            car_charge_limit=int(self.inputs["car_charge_limit"].get()),
            ha_switch_on=self.inputs.get("ha_switch_on").get() if self.inputs.get("ha_switch_on") is not None else False,
        )

    def sim_user_start(self):
        self.inputs["chg_state"].set("Charging")
        self.inputs["api_state"].set("online")
        self.run_logic()
    def sim_user_stop(self):
        self.inputs["chg_state"].set("Stopped")
        self.run_logic()

    def _add_combo(self, parent, key, label, values, row, default_idx=0):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="e", padx=5)
        cb = ttk.Combobox(parent, values=values, state="readonly", width=15)
        try: cb.current(default_idx)
        except: pass
        cb.grid(row=row, column=1, columnspan=2, sticky="ew", padx=5)
        self.inputs[key] = cb
    def _add_entry(self, parent, key, label, default, row):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="e", padx=5)
        e = ttk.Entry(parent, width=10)
        e.insert(0, str(default))
        e.grid(row=row, column=1, columnspan=2, sticky="ew", padx=5)
        self.inputs[key] = e
    def _add_slider(self, parent, key, label, min_v, max_v, default, row):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="e", padx=5)
        var = tk.DoubleVar(value=default)
        s = ttk.Scale(parent, from_=min_v, to=max_v, variable=var, orient="horizontal")
        s.grid(row=row, column=1, sticky="ew", padx=5)
        lbl = ttk.Label(parent, text=str(int(default)), width=4)
        lbl.grid(row=row, column=2, sticky="w")
        s.configure(command=lambda v: lbl.configure(text=f"{float(v):.0f}"))
        self.inputs[key] = var

    def run_logic(self):
        try:
            state = self._collect_state()
            self.log_buffer = []
            decision = self.brain.decide(state)
            self._update_ui(decision, state)
            self._simulate_feedback(decision)
            
            if self.log_buffer:
                self.log_widget.config(state='normal')
                for l in self.log_buffer: self.log_widget.insert(tk.END, l + "\n")
                self.log_widget.see(tk.END)
                self.log_widget.config(state='disabled')
                
            if decision.notifications:
                self.tele_widget.config(state='normal')
                for title, msg in decision.notifications:
                    # Rimosso il timestamp qui
                    self.tele_widget.insert(tk.END, f"\n──────────────\n{title}\n{msg}\n")
                self.tele_widget.see(tk.END)
                self.tele_widget.config(state='disabled')
                
        except Exception as e: print(e)

    def _update_ui(self, d: TeslaDecision, s: TeslaState):
        colors = {Action.NONE: "#ccc", Action.START_CHARGE: "#2ecc71", Action.STOP_CHARGE: "#e74c3c", Action.SET_AMPS: "#3498db", Action.WAKE_UP: "#f1c40f"}
        txt = d.action.name if d.action != Action.NONE else "NESSUNA AZIONE"
        self.lbl_action_box.config(text=txt, bg=colors.get(d.action, "#ccc"), fg="white" if d.action != Action.WAKE_UP else "black")
        self.lbl_status.config(text=d.status, fg=d.color)
        self.lbl_reason.config(text=f"Reason: {d.reason}")

        self.sensors_ui["sensor_inizio_consigliato"].config(text=d.sensor_start_msg)
        self.sensors_ui["sensor_info_display"].config(text=d.sensor_info)
        self.sensors_ui["sensor_fine_carica"].config(text=d.end_time)
        self.sensors_ui["sensor_range_at_target"].config(text=f"{d.est_range_at_target} km")
        self.sensors_ui["sensor_session_energy"].config(text=f"{d.session_kwh:.2f}")
        self.sensors_ui["sensor_session_efficiency"].config(text=f"{d.session_eff:.1f}")

        house_load = int(s.grid_w - s.real_power_w)
        self.lbl_budget_text.config(text=f"🏠 {house_load}W + 🚗 {d.available_w}W <= ⚡ {s.limit_w}W | Max Auto: {d.calc_amps}A")

        sw_txt = "ON" if d.switch_cmd else ("OFF" if d.switch_cmd is False else "--")
        sw_fg = "green" if d.switch_cmd else ("red" if d.switch_cmd is False else "black")
        self.lbl_switch.config(text=f"SWITCH: {sw_txt}", fg=sw_fg)
        self.lbl_amps.config(text=f"AMPS: {d.amps_cmd if d.amps_cmd else '--'}")

    def _simulate_feedback(self, d: TeslaDecision):
        if d.action == Action.START_CHARGE: self.inputs["chg_state"].set("Charging")
        if d.action == Action.STOP_CHARGE: self.inputs["chg_state"].set("Stopped")
        if d.amps_cmd: self.inputs["current_amps"].set(d.amps_cmd)

    def start_auto_loop(self):
        if not self.auto_loop_enabled:
            return
        # execute one cycle and schedule next only if still enabled
        self.run_logic()
        try:
            if self._after_id:
                self.after_cancel(self._after_id)
        except Exception:
            pass
        self._after_id = self.after(1000, self.start_auto_loop)

    def toggle_auto_loop(self):
        # Toggle the automatic scheduling so user can inspect a static state
        if self.auto_loop_enabled:
            # disable
            self.auto_loop_enabled = False
            try:
                if self._after_id:
                    self.after_cancel(self._after_id)
                    self._after_id = None
            except Exception:
                pass
            self.btn_toggle_auto.config(text="▶ RESUME AUTO")
            self._log_capture("UI: Auto loop disabilitato dall'utente")
        else:
            # enable and kick off loop
            self.auto_loop_enabled = True
            self.btn_toggle_auto.config(text="⏸ STOP AUTO")
            self._log_capture("UI: Auto loop riattivato dall'utente")
            self.start_auto_loop()

if __name__ == "__main__":
    app = TeslaSimApp()
    app.mainloop()