export function sampleCaptureSummary(mode, samples, assignments) {
    const cameras = assignments.map(
        function assignedSlot(assignment) {
            return assignment.slot;
        }
    );

    const framesPerSample = mode === 'double_exposure_ab' ? 2 : 1;

    return {
        mode,
        samples,
        cameras,
        framesPerCamera: samples * framesPerSample
    };
}
