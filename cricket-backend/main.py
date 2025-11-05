from fastapi import FastAPI, File, UploadFile, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import cv2
import numpy as np
import datetime
import os
import logging
from collections import deque
# We use ultralytics.YOLO for detection and deep_sort_realtime for tracking
from ultralytics import YOLO 
from deep_sort_realtime.deepsort_tracker import DeepSort

# ------------------------------------------------------------
# Logging Configuration
# ------------------------------------------------------------
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

# ------------------------------------------------------------
# 🧭 DeepSORT Tracker Wrapper
# ------------------------------------------------------------
class DeepSortTracker:
    def __init__(self, max_age=15, n_init=2):
        """Wrapper around the deep_sort_realtime library for object tracking."""
        self.tracker = DeepSort(max_age=max_age, n_init=n_init)
        logging.info("✅ DeepSortTracker initialized.")

    def update(self, detections, frame):
        """Updates DeepSORT with the latest YOLO detections."""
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
            ltrb = t.to_ltrb() # (l, t, r, b)
            tracked_detections.append(ltrb)
            tracked_ids.append(t.track_id)

        return tracked_detections, tracked_ids

# ------------------------------------------------------------
# 🏏 Cricket Run Tracker Logic (State-based Crease Crossing)
# ------------------------------------------------------------
class CricketRunTracker:
    def __init__(self, crease_buffer=30):
        # Y-coordinates of the two crease lines
        self.crease_y_a = None 
        self.crease_y_b = None
        self.crease_buffer = crease_buffer 
        # State for each player: ID -> {'current_crease': 'A'/'B', 'crossed_this_run': False, 'pos_history': deque}
        self.player_states = {} 
        self.total_runs = 0
        self.run_cycle_frames = 0 # Cooldown counter

    def set_crease_positions(self, crease_detections):
        """Sets the reference crease positions (Y-coordinates)."""
        if len(crease_detections) < 2:
            return

        y_positions = [int((det[1] + det[3]) / 2) for det in crease_detections]
        sorted_y = sorted(y_positions)
        
        # A is Top Crease (smaller Y), B is Bottom Crease (larger Y)
        self.crease_y_a = sorted_y[0]
        self.crease_y_b = sorted_y[-1]
        logging.info(f"🏏 Crease Y positions set: A (Top)={self.crease_y_a}, B (Bottom)={self.crease_y_b}")

    def update_player_positions(self, player_detections, player_ids):
        """Updates player states and position history."""
        active_ids = set(player_ids)
        
        # Cleanup inactive players
        for pid in list(self.player_states.keys()):
            if pid not in active_ids:
                del self.player_states[pid]
        
        for det, pid in zip(player_detections, player_ids):
            x1, y1, x2, y2 = det
            # Reference point for run counting is the bottom edge (feet)
            cy = y2 
            
            # Initialize new player state
            if pid not in self.player_states:
                initial_crease = None
                if self.crease_y_a is not None and self.crease_y_b is not None:
                    # Assign initial crease based on nearest line
                    initial_crease = 'A' if abs(cy - self.crease_y_a) < abs(cy - self.crease_y_b) else 'B'
                
                self.player_states[pid] = {
                    'current_crease': initial_crease,
                    'crossed_this_run': False,
                    'pos_history': deque([cy], maxlen=10)
                }
            
            self.player_states[pid]['pos_history'].append(cy)

    def detect_runs(self):
        """Detects runs based on both players reaching the opposite crease."""
        if self.crease_y_a is None or len(self.player_states) < 2:
            return self.total_runs, []

        run_events = []
        player_ids = list(self.player_states.keys())
        COOLDOWN_FRAMES = 5 
        
        # --- 1. Update Individual Player Crossing Status ---
        for pid in player_ids:
            state = self.player_states[pid]
            if not state['current_crease']: continue
            
            current_y = state['pos_history'][-1]
            target_crease = 'B' if state['current_crease'] == 'A' else 'A'
            target_y = self.crease_y_b if target_crease == 'B' else self.crease_y_a
            
            # Check if player is *in* the target crease zone (feet are close to the line)
            is_in_target_crease = abs(current_y - target_y) <= self.crease_buffer
            
            if is_in_target_crease and not state['crossed_this_run']:
                state['crossed_this_run'] = True
                
        # --- 2. Check for Run Completion (Coordinated Cross) ---
        if self.run_cycle_frames > 0:
            self.run_cycle_frames -= 1
            return self.total_runs, []

        if len(player_ids) >= 2:
            # Check only the first two tracked players for the run
            p1_id, p2_id = player_ids[0], player_ids[1] 
            p1_state, p2_state = self.player_states.get(p1_id), self.player_states.get(p2_id)
            
            if p1_state and p2_state and p1_state['crossed_this_run'] and p2_state['crossed_this_run']:
                
                self.total_runs += 1
                
                # State Transition: Swap ends and reset crossing flags
                p1_state['current_crease'] = 'B' if p1_state['current_crease'] == 'A' else 'A'
                p2_state['current_crease'] = 'B' if p2_state['current_crease'] == 'A' else 'A'
                p1_state['crossed_this_run'] = False
                p2_state['crossed_this_run'] = False
                
                self.run_cycle_frames = COOLDOWN_FRAMES
                
                logging.info(f"🏃‍♂️ Run detected! Total = {self.total_runs}")
                run_events.append({"type": "run", "players": (p1_id, p2_id)})

        return self.total_runs, run_events

    def reset_full(self):
        """Resets all state for a new video/over/match."""
        self.player_states.clear()
        self.crease_y_a = None
        self.crease_y_b = None
        self.total_runs = 0
        self.run_cycle_frames = 0
        logging.info("🔄 CricketRunTracker full reset.")


# ------------------------------------------------------------
# 🧠 Run Detection (YOLO + DeepSORT + Cricket Logic)
# ------------------------------------------------------------
class RunDetection:
    def __init__(self, model_path="run_detect.pt"):
        # Load model using ultralytics YOLO class
        self.model = YOLO(model_path)
        self.tracker = DeepSortTracker()
        self.run_tracker = CricketRunTracker(crease_buffer=30)
        
        # Determine class IDs based on model names (assuming default YOLO ordering)
        self.class_names = self.model.names
        # Find the class IDs for 'Player' and 'Crease'
        self.player_cls = [k for k, v in self.class_names.items() if v == 'Player'][0] if 'Player' in self.class_names.values() else 0
        self.crease_cls = [k for k, v in self.class_names.items() if v == 'Crease'][0] if 'Crease' in self.class_names.values() else 1
        
        logging.info(f"Model initialized. Player ID: {self.player_cls}, Crease ID: {self.crease_cls}")


    def process_frame(self, frame):
        """Runs YOLO detection + DeepSORT tracking + Run detection logic."""
        results = self.model(frame, verbose=False)[0]
        yolo_detections = []
        crease_detections = []

        for box in results.boxes:
            x1, y1, x2, y2 = box.xyxy[0].tolist()
            conf = float(box.conf[0])
            cls = int(box.cls[0])
            
            if conf > 0.5: # Global detection confidence threshold
                det = [x1, y1, x2, y2, conf, cls]
                if cls == self.player_cls:
                    yolo_detections.append(det)
                elif cls == self.crease_cls:
                    crease_detections.append(det)

        # 1. Set Crease Positions (If needed)
        if crease_detections and self.run_tracker.crease_y_a is None:
            crease_bboxes = [[d[0], d[1], d[2], d[3]] for d in crease_detections]
            self.run_tracker.set_crease_positions(crease_bboxes)

        # 2. DeepSORT Tracking
        tracked_detections, tracked_ids = self.tracker.update(yolo_detections, frame)

        # 3. Update Run Tracker State and Detect Runs
        if tracked_detections:
            self.run_tracker.update_player_positions(tracked_detections, tracked_ids)
            total_runs, events = self.run_tracker.detect_runs()
        else:
            total_runs = self.run_tracker.total_runs
            events = []

        return {"total_runs": total_runs, "events": events}


# ------------------------------------------------------------
# 🧩 FastAPI App Setup
# ------------------------------------------------------------
app = FastAPI(title="🏏 Cricket Run Detection API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ------------------------------------------------------------
# Pydantic Model
# ------------------------------------------------------------
class Scoreboard(BaseModel):
    team: str = "Team Dil"
    striker: str = "P1"
    non_striker: str = "P2"
    total_score: int
    runs_scored_this_video: int = 0 # Renamed for clarity in video endpoint
    decision: str
    out_detected: bool = False

# ------------------------------------------------------------
# Global Variables and Initialization
# ------------------------------------------------------------
# Initialize the global detector once
global_detector = RunDetection(model_path="run_detect.pt")
current_total_runs = 0
total_score_log = []

# ------------------------------------------------------------
# Utility Function
# ------------------------------------------------------------
def append_to_log(scoreboard: Scoreboard):
    with open("scoreboard_log.txt", "a") as f:
        timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        f.write(
            f"{timestamp} - Score: {scoreboard.total_score}, Run Update: {scoreboard.runs_scored_this_video}, Decision: {scoreboard.decision}\n"
        )
    global total_score_log
    total_score_log.append(scoreboard.dict())

# ------------------------------------------------------------
# Root and Reset Endpoints
# ------------------------------------------------------------
@app.get("/")
def root():
    return {"message": "🏏 Welcome to Cricket Run Detection API"}

@app.post("/reset-score")
def reset_score():
    """Resets the global score and the internal tracker state."""
    global current_total_runs, total_score_log
    current_total_runs = 0
    total_score_log = []
    global_detector.run_tracker.reset_full()
    logging.info("Global score and tracker state reset.")
    return {"message": "Scoreboard and Tracker successfully reset."}


# ------------------------------------------------------------
# Single Frame Detection
# ------------------------------------------------------------
@app.post("/process-frame", response_model=Scoreboard)
async def process_frame(file: UploadFile = File(...)):
    """Processes a single frame for detection and run update."""
    global current_total_runs
    
    try:
        contents = await file.read()
        frame = cv2.imdecode(np.frombuffer(contents, np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            raise HTTPException(status_code=400, detail="Invalid frame data.")

        # Use the global detector for single frame processing
        result = global_detector.process_frame(frame)
        runs_since_last_reset = result["total_runs"]

        new_runs = 0
        decision = "No run detected"
        
        if runs_since_last_reset > current_total_runs:
            new_runs = runs_since_last_reset - current_total_runs
            current_total_runs = runs_since_last_reset
            decision = f"{new_runs} run(s) completed!"
            
        scoreboard = Scoreboard(
            total_score=current_total_runs,
            runs_scored_this_video=new_runs,
            decision=decision
        )
        
        append_to_log(scoreboard)
        return scoreboard

    except Exception as e:
        logging.error(f"❌ Error in process_frame: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Internal Server Error: {str(e)}")


# ------------------------------------------------------------
# Video File Detection (FIXED for Repeated Playback)
# ------------------------------------------------------------
@app.post("/process-video", response_model=list[Scoreboard])
async def process_video(file: UploadFile = File(...)):
    """Processes an entire video and updates the score."""
    global current_total_runs
    
    # 1. Create a LOCAL, fresh detector for this video
    # This ensures state isolation and prevents conflicts with the global score logic.
    local_detector = RunDetection(model_path="run_detect.pt")
    local_detector.run_tracker.reset_full() 
    
    runs_detected_in_video = 0 # Tracks runs counted internally by this video's tracker
    results_list = []
    
    try:
        temp_filename = f"temp_video_{datetime.datetime.now().timestamp()}_{file.filename}"
        with open(temp_filename, "wb") as f:
            f.write(await file.read())

        cap = cv2.VideoCapture(temp_filename)
        if not cap.isOpened():
            raise HTTPException(status_code=400, detail="Could not open video file.")

        frame_interval = 2 # Process every 2nd frame for speed
        frame_idx = 0

        while True:
            ret, frame = cap.read()
            if not ret:
                break

            if frame_idx % frame_interval == 0:
                # Use the LOCAL detector instance
                result = local_detector.process_frame(frame)
                
                # runs_in_video: The total count detected by the local tracker (e.g., 1 or 2)
                runs_in_video = result["total_runs"] 

                # If the local tracker detects MORE runs than it previously had in this video
                if runs_in_video > runs_detected_in_video:
                    new_runs = runs_in_video - runs_detected_in_video
                    runs_detected_in_video = runs_in_video # Update local counter
                    
                    # Update the global cumulative score
                    current_total_runs += new_runs 
                    
                    scoreboard = Scoreboard(
                        total_score=current_total_runs,
                        runs_scored_this_video=new_runs,
                        decision=f"{new_runs} run(s) detected in video"
                    )
                    
                    append_to_log(scoreboard)
                    results_list.append(scoreboard)

            frame_idx += 1

        cap.release()
        os.remove(temp_filename)

        if not results_list:
            results_list.append(Scoreboard(
                total_score=current_total_runs,
                runs_scored_this_video=0,
                decision="No new runs detected in video"
            ))

        return results_list

    except Exception as e:
        # Cleanup temp file on error
        if os.path.exists(temp_filename):
            os.remove(temp_filename)
            
        logging.error(f"❌ Error in process_video: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))