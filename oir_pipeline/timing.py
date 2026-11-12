"""Explicit experiment timing. All stored times are seconds, indices zero-based."""
import numpy as np


def validate_timestamps(values, count=None):
    time = np.asarray(values, dtype=float)
    if time.ndim != 1 or not len(time) or (count is not None and len(time) != count):
        raise ValueError('One timestamp per frame is required.')
    if not np.isfinite(time).all() or (np.diff(time) <= 0).any():
        raise ValueError('Timestamps must be finite and strictly increasing.')
    return time


def verified_timing(count, interval_s, source):
    if not source or not str(source).strip():
        raise ValueError('A verified frame interval requires its source.')
    interval = float(interval_s)
    if not np.isfinite(interval) or interval <= 0:
        raise ValueError('Frame interval in seconds must be positive and finite.')
    return {'timestamps_s': (np.arange(count) * interval).tolist(),
            'timing_source': str(source), 'timing_kind': 'verified_interval',
            'frame_interval_s': interval, 'frame_indexing': 'zero-based'}


def normalize_events(events, timestamps):
    time = validate_timestamps(timestamps)
    result = []
    for original in events:
        event = dict(original)
        if 'frame_number' in event:
            if event.get('frame_indexing') not in ('zero-based', 'one-based'):
                raise ValueError('Frame event requires explicit zero-based or one-based indexing.')
            number = float(event['frame_number'])
            index = int(number) - (event['frame_indexing'] == 'one-based')
            if number != int(number) or not 0 <= index < len(time):
                raise ValueError('Event frame is outside the recording or is not an integer.')
            event['input_frame_number'] = event.pop('frame_number')
            event['input_frame_indexing'] = event.pop('frame_indexing')
            event['start_s'] = float(time[index])
            event['converted_using_timestamps_s'] = float(time[index])
        start = float(event['start_s'])
        if not np.isfinite(start) or start < 0:
            raise ValueError('Event start must be finite seconds >= 0.')
        duration = event.get('duration_ms')
        if duration is not None:
            duration = float(duration)
            if not np.isfinite(duration) or duration < 0:
                raise ValueError('Pulse duration must be finite milliseconds >= 0.')
            end = start + duration / 1000
            if event.get('end_s') is not None and not np.isclose(float(event['end_s']), end):
                raise ValueError('Pulse duration and end time disagree.')
            event['duration_ms'], event['end_s'] = duration, end
        elif event.get('end_s') is not None:
            end = float(event['end_s'])
            if not np.isfinite(end) or end < start:
                raise ValueError('Event end precedes its start.')
            event['duration_ms'] = (end - start) * 1000
        window = event.get('response_window_s')
        if window is not None and (not np.isfinite(float(window)) or float(window) <= 0):
            raise ValueError('Response window must be positive seconds.')
        index = int(np.searchsorted(time, start, side='left'))
        event.update(start_s=start, first_frame_at_or_after_index_0=index if index < len(time) else None,
                     label=event.get('label', 'Stimulus'), source=event.get('source', 'user entry'))
        result.append(event)
    return sorted(result, key=lambda event: event['start_s'])
