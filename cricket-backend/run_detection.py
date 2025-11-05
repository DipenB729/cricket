import cv2
import numpy as np
import logging
from collections import deque
import torch
# Make sure you have installed 'deep-sort-realtime' and 'ultralytics'
from deep_sort_realtime.deepsort_tracker import DeepSort 
from ultralytics.utils.plotting import Annotator # Recommended for drawing with YOLO

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

# --- DEPENDENCY MODULES (from previous update) ---

# 🧭 DeepSORT Tracker Wrapper
class DeepSortTracker:
    def __init__(self, max_age=15, n_init=2):
        self.tracker = DeepSort(max_age=max_age, n_init=n_init)
        logging.info("✅ DeepSortTracker initialized.")

    def update(self, detections, frame):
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

# 🏏 Cricket Run Tracker Logic
class CricketRunTracker:
    def __init__(self, crease_buffer=20):
        self.crease_y_a = None 
        self.crease_y_b = None
        self.crease_buffer = crease_buffer 
        self.player_states = {} 
        self.total_runs = 0
        self.run_cycle_frames = 0 
        logging.info("🏏 CricketRunTracker initialized.")

    def set_crease_positions(self, crease_detections):
        if len(crease_detections) < 2:
            logging.warning("⚠️ Less than two creases detected. Cannot set boundaries.")
            return

        y_positions = [int((det[1] + det[3]) / 2) for det in crease_detections]
        sorted_y = sorted(y_positions)
        
        # Define Crease A (Top/Non-striker's) and Crease B (Bottom/Striker's)
        self.crease_y_a = sorted_y[0]
        self.crease_y_b = sorted_y[-1]

        logging.info(f"🏏 Crease Y positions set: A (Top)={self.crease_y_a}, B (Bottom)={self.crease_y_b}")

    def update_player_positions(self, player_detections, player_ids):
        active_ids = set(player_ids)
        
        for pid in list(self.player_states.keys()):
            if pid not in active_ids:
                del self.player_states[pid]
        
        current_tracks = {}
        for det, pid in zip(player_detections, player_ids):
            x1, y1, x2, y2 = det
            # Use the bottom edge (feet position) for the run-out check
            cx = int((x1 + x2) / 2)
            cy = y2 
            current_tracks[pid] = (cx, cy)
            
            # Initialize new player state
            if pid not in self.player_states:
                if self.crease_y_a is not None and self.crease_y_b is not None:
                    initial_crease = 'A' if abs(cy - self.crease_y_a) < abs(cy - self.crease_y_b) else 'B'
                    self.player_states[pid] = {
                        'current_crease': initial_crease,
                        'crossed_this_run': False,
                        'pos_history': deque([cy], maxlen=10) 
                    }
                else:
                    self.player_states[pid] = {'current_crease': None, 'crossed_this_run': False, 'pos_history': deque([cy], maxlen=10)}
            
            # Update position history
            self.player_states[pid]['pos_history'].append(cy)

        return current_tracks

    def detect_runs(self, frame_number):
        if self.crease_y_a is None or len(self.player_states) < 2:
            return self.total_runs, []

        run_events = []
        player_ids = list(self.player_states.keys())
        COOLDOWN_FRAMES = 5 
        
        # --- 1. Update Individual Player Crossing Status ---
        for pid in player_ids:
            state = self.player_states[pid]
            current_y = state['pos_history'][-1]
            
            # Determine the target crease (the one opposite their current end)
            target_crease = 'B' if state['current_crease'] == 'A' else 'A'
            target_y = self.crease_y_b if target_crease == 'B' else self.crease_y_a
            
            # Check if player is *in* the target crease zone (feet are close to the line)
            is_in_target_crease = abs(current_y - target_y) <= self.crease_buffer
            
            if is_in_target_crease and not state['crossed_this_run']:
                state['crossed_this_run'] = True
                
        # --- 2. Check for Run Completion (Both players crossed) ---
        
        if self.run_cycle_frames > 0:
            self.run_cycle_frames -= 1
            return self.total_runs, []

        if len(player_ids) >= 2:
            p1_id, p2_id = player_ids[0], player_ids[1] # Use the first two tracked IDs
            p1_state, p2_state = self.player_states[p1_id], self.player_states[p2_id]
            
            # Run condition: Both players have reached their opposite crease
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


# --- MAIN PROCESSING LOOP ---
def run_detection(video_path, model_weights_path='run_detect.pt'):
    """
    Main function to perform object detection, tracking, and run counting.
    """
    # 1. Initialize YOLOv5 Model
    try:
        # Load custom trained YOLOv5 model
        model = torch.hub.load('ultralytics/yolov5', 'custom', path=model_weights_path, force_reload=True)
        # Assuming you trained with 'Player' (class 0) and 'Crease' (class 1 or more)
        class_names = model.names
        logging.info(f"🎯 Model loaded. Classes: {class_names}")
    except Exception as e:
        logging.error(f"Failed to load YOLOv5 model: {e}")
        return

    # 2. Initialize Trackers and Counters
    tracker = DeepSortTracker()
    run_counter = CricketRunTracker(crease_buffer=30) # Adjust buffer based on video scale

    # 3. Setup Video Input/Output
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        logging.error(f"Cannot open video file: {video_path}")
        return

    frame_width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    frame_height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    fps = cap.get(cv2.CAP_PROP_FPS)
    logging.info(f"🎥 Video properties: {frame_width}x{frame_height} @ {fps} FPS")

    # Define output video writer (optional)
    out = cv2.VideoWriter('run_count_output.mp4', 
                          cv2.VideoWriter_fourcc(*'mp4v'), 
                          fps, 
                          (frame_width, frame_height))

    frame_number = 0
    crease_positions_set = False

    while cap.isOpened():
        ret, frame = cap.read()
        if not ret:
            break
        frame_number += 1
        
        # 4. Perform Detection
        results = model(frame)
        
        # Convert YOLOv5 results to pandas DataFrame for easy access
        detections_df = results.pandas().xyxy[0]
        
        # Filter detections for Player and Crease
        player_detections_yolo = []
        crease_detections_yolo = []
        
        for index, row in detections_df.iterrows():
            x1, y1, x2, y2, conf, cls_id = int(row['xmin']), int(row['ymin']), int(row['xmax']), int(row['ymax']), row['confidence'], row['class']
            cls_name = class_names[cls_id]

            if cls_name == 'Player' and conf > 0.5: # Use a suitable confidence threshold
                player_detections_yolo.append([x1, y1, x2, y2, conf, cls_name])
            
            elif cls_name == 'Crease' and conf > 0.7:
                crease_detections_yolo.append([x1, y1, x2, y2, conf, cls_name])

        # 5. Set Crease Positions (Do this only once)
        if not crease_positions_set and len(crease_detections_yolo) >= 2:
            # We only need the bounding box [x1, y1, x2, y2] for the crease detections
            crease_bboxes = [[d[0], d[1], d[2], d[3]] for d in crease_detections_yolo]
            run_counter.set_crease_positions(crease_bboxes)
            crease_positions_set = True
            
        # 6. DeepSORT Tracking
        tracked_dets, tracked_ids = tracker.update(player_detections_yolo, frame)

        # 7. Update Run Counter State
        if crease_positions_set:
            run_counter.update_player_positions(tracked_dets, tracked_ids)
            total_runs, run_events = run_counter.detect_runs(frame_number)
        else:
            total_runs = 0
            
        # 8. Visualization
        annotator = Annotator(frame, line_width=2)
        
        # Draw tracked player boxes and IDs
        for det, pid in zip(tracked_dets, tracked_ids):
            x1, y1, x2, y2 = det.astype(int)
            
            # Get the player's current crease status for display
            player_state = run_counter.player_states.get(pid, {})
            crease_status = player_state.get('current_crease', '?')
            
            label = f"ID:{pid} | End:{crease_status}"
            annotator.box_label((x1, y1, x2, y2), label, color=(0, 255, 0))
        
        # Draw Crease Lines/Zones (Optional for visual confirmation)
        if run_counter.crease_y_a is not None:
            cv2.line(frame, (0, run_counter.crease_y_a), (frame_width, run_counter.crease_y_a), (255, 0, 0), 2)
            cv2.putText(frame, "Crease A", (frame_width - 100, run_counter.crease_y_a - 10), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 0, 0), 2)
        if run_counter.crease_y_b is not None:
            cv2.line(frame, (0, run_counter.crease_y_b), (frame_width, run_counter.crease_y_b), (0, 0, 255), 2)
            cv2.putText(frame, "Crease B", (frame_width - 100, run_counter.crease_y_b + 20), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 255), 2)


        # Display Run Count
        cv2.putText(frame, f"Total Runs: {total_runs}", (10, 50), cv2.FONT_HERSHEY_SIMPLEX, 1, (255, 255, 255), 3, cv2.LINE_AA)

        # 9. Show and Save Frame
        cv2.imshow("Run Detection", frame)
        out.write(frame)

        if cv2.waitKey(1) & 0xFF == ord('q'):
            break

    # 10. Cleanup
    cap.release()
    out.release()
    cv2.destroyAllWindows()
    logging.info(f"Process finished. Final Run Count: {run_counter.total_runs}")

if __name__ == '__main__':
    # --- IMPORTANT: CHANGE THESE PATHS ---
    VIDEO_FILE = 'path/to/your/cricket_match_video.mp4'  # <-- **Change this to your video file path**
    MODEL_PATH = 'run_detect.pt'                        # <-- **Ensure 'run_detect.pt' is in the correct path**
    # -------------------------------------
    
    run_detection(VIDEO_FILE, MODEL_PATH)