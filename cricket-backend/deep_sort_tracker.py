import cv2
import numpy as np
import logging
from collections import deque
from deep_sort_realtime.deepsort_tracker import DeepSort

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')


# ------------------------------------------------------------
# 🧭 DeepSORT Tracker Wrapper (NO CHANGE NEEDED)
# ------------------------------------------------------------
class DeepSortTracker:
    def __init__(self, max_age=15, n_init=2):
        """
        Wrapper around the deep_sort_realtime library for object tracking.
        Tracks players across frames and gives each one a unique ID.
        """
        self.tracker = DeepSort(max_age=max_age, n_init=n_init)
        logging.info("✅ DeepSortTracker initialized.")

    def update(self, detections, frame):
        """
        Updates DeepSORT with the latest YOLO detections.
        detections: list of [x1, y1, x2, y2, conf, cls]
        Returns: (tracked_detections, tracked_ids)
        """
        if len(detections) == 0:
            return [], []

        det_for_tracker = []
        for det in detections:
            x1, y1, x2, y2, conf, cls = det
            # DeepSORT expects (x, y, w, h)
            det_for_tracker.append(([x1, y1, x2 - x1, y2 - y1], conf, cls))

        tracks = self.tracker.update_tracks(det_for_tracker, frame=frame)

        tracked_detections = []
        tracked_ids = []
        for t in tracks:
            if not t.is_confirmed():
                continue
            ltrb = t.to_ltrb() # bounding box in (l, t, r, b) format
            tracked_detections.append(ltrb)
            tracked_ids.append(t.track_id)

        return tracked_detections, tracked_ids


# ------------------------------------------------------------
# 🏏 Cricket Run Tracker Logic (UPDATED)
# ------------------------------------------------------------
class CricketRunTracker:
    def __init__(self, crease_buffer=20):
        # Y-coordinates of the two crease lines
        self.crease_y_a = None 
        self.crease_y_b = None
        # Buffer for the player's feet to be considered 'in' the crease
        self.crease_buffer = crease_buffer 

        # State for each player: ID -> {'current_crease': 'A'/'B', 'runs_completed': 0, 'crossed_this_run': False}
        self.player_states = {} 
        self.total_runs = 0
        self.run_cycle_frames = 0 # Frame counter for run cycle timeout/cooldown

        logging.info("🏏 CricketRunTracker initialized.")

    # -------------------------------------
    def set_crease_positions(self, crease_detections):
        """
        Sets the reference crease positions (Y-coordinates).
        Expects ltrb bounding boxes for the 'Crease' class.
        We'll use the Y-center of the crease boxes.
        """
        if len(crease_detections) < 2:
            logging.warning("⚠️ Less than two creases detected. Cannot set boundaries.")
            return

        y_positions = [int((det[1] + det[3]) / 2) for det in crease_detections]
        sorted_y = sorted(y_positions)
        
        # Define Crease A (Top/Non-striker's) and Crease B (Bottom/Striker's)
        self.crease_y_a = sorted_y[0]
        self.crease_y_b = sorted_y[-1]

        logging.info(f"🏏 Crease Y positions set: A (Top)={self.crease_y_a}, B (Bottom)={self.crease_y_b}")

    # -------------------------------------
    def update_player_positions(self, player_detections, player_ids):
        """
        Updates the player state, checking if they've crossed into the opposite crease.
        """
        
        # 1. Update active players and remove old ones
        active_ids = set(player_ids)
        
        for pid in list(self.player_states.keys()):
            if pid not in active_ids:
                # Player lost/out of frame, remove state
                del self.player_states[pid]
        
        # 2. Initialize new players and update position
        current_tracks = {}
        for det, pid in zip(player_detections, player_ids):
            x1, y1, x2, y2 = det
            # Use the bottom-center (feet position) for the run-out check
            cx = int((x1 + x2) / 2)
            cy = y2 
            current_tracks[pid] = (cx, cy)
            
            # Initialize new player state
            if pid not in self.player_states:
                # Heuristic: Assign initial crease based on position
                if self.crease_y_a is not None and self.crease_y_b is not None:
                    # Closer to A (Top) or B (Bottom)?
                    initial_crease = 'A' if abs(cy - self.crease_y_a) < abs(cy - self.crease_y_b) else 'B'
                    self.player_states[pid] = {
                        'current_crease': initial_crease,
                        'runs_completed': 0,
                        'crossed_this_run': False,
                        'pos_history': deque([cy], maxlen=10) # Keep short history for velocity check
                    }
                else:
                    self.player_states[pid] = {'current_crease': None, 'runs_completed': 0, 'crossed_this_run': False, 'pos_history': deque([cy], maxlen=10)}
            
            # Update position history
            self.player_states[pid]['pos_history'].append(cy)

        return current_tracks

    # -------------------------------------
    def detect_runs(self, frame_number):
        """
        Detects runs based on players successfully swapping creases.
        """
        if self.crease_y_a is None or len(self.player_states) < 2:
            return self.total_runs, []

        run_events = []
        player_ids = list(self.player_states.keys())
        
        # Cooldown period (e.g., 5 frames) to prevent multiple counts from one crossing
        COOLDOWN_FRAMES = 5 
        
        # --- 1. Update Individual Player Crossing Status ---
        for pid in player_ids:
            state = self.player_states[pid]
            current_y = state['pos_history'][-1]
            
            target_crease = 'B' if state['current_crease'] == 'A' else 'A'
            target_y = self.crease_y_b if target_crease == 'B' else self.crease_y_a
            
            # Check if player is *in* the target crease zone
            # Player is considered 'in' the crease if their feet (y2) are close to the target crease line
            is_in_target_crease = abs(current_y - target_y) <= self.crease_buffer
            
            if is_in_target_crease and not state['crossed_this_run']:
                # The player has reached the opposite crease
                state['crossed_this_run'] = True
                
        # --- 2. Check for Run Completion (Both players crossed) ---
        
        # Check if the run cycle is currently active (run_cycle_frames > 0)
        # and skip counting logic to wait for cooldown.
        if self.run_cycle_frames > 0:
            self.run_cycle_frames -= 1
            return self.total_runs, []


        # Assuming two main players: P1 and P2
        if len(player_ids) >= 2:
            p1_id, p2_id = player_ids[0], player_ids[1]
            p1_state, p2_state = self.player_states[p1_id], self.player_states[p2_id]
            
            # Run condition: Both players have crossed their initial crease lines 
            if p1_state['crossed_this_run'] and p2_state['crossed_this_run']:
                
                # Increment run count
                self.total_runs += 1
                
                # --- State Transition (Run Completed) ---
                
                # Swap their 'current_crease' state 
                p1_state['current_crease'] = 'B' if p1_state['current_crease'] == 'A' else 'A'
                p2_state['current_crease'] = 'B' if p2_state['current_crease'] == 'A' else 'A'
                
                # Reset their 'crossed_this_run' flag for the next run cycle
                p1_state['crossed_this_run'] = False
                p2_state['crossed_this_run'] = False
                
                # Start cooldown
                self.run_cycle_frames = COOLDOWN_FRAMES
                
                logging.info(f"🏃‍♂️ Run detected! Total = {self.total_runs}. New positions: P1={p1_state['current_crease']}, P2={p2_state['current_crease']}")
                run_events.append({"type": "run", "players": (p1_id, p2_id)})

        return self.total_runs, run_events

    # -------------------------------------
    def cleanup_old_tracks(self, active_ids=None):
        """
        (Optional) Removes inactive players from memory. Done inside update_player_positions now.
        """
        pass

    # -------------------------------------
    def reset(self):
        """
        Resets run tracking for new over/match.
        """
        self.player_states.clear()
        self.crease_y_a = None
        self.crease_y_b = None
        self.total_runs = 0
        self.run_cycle_frames = 0
        logging.info("🔄 CricketRunTracker reset.")