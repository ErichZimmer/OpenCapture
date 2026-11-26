// A fixed seeded intensity field supplies illustrative particle images without a camera.
const noiseSize = 256;
const noise = new Float32Array(noiseSize * noiseSize);
let randomState = 0x6f70656e;
for (let index = 0; index < noise.length; index++) {
    randomState = (Math.imul(1664525, randomState) + 1013904223) >>> 0;
    noise[index] = randomState / 4294967296;
}

function intensityNoise(x, y) {
    const xFloor = Math.floor(x);
    const yFloor = Math.floor(y);
    const column = xFloor & 255;
    const row = (yFloor & 255) * noiseSize;
    const nextColumn = (column + 1) & 255;
    const nextRow = ((yFloor + 1) & 255) * noiseSize;

    const xFraction = x - xFloor;
    const yFraction = y - yFloor;
    const weightX = xFraction * xFraction * (3 - 2 * xFraction);
    const weightY = yFraction * yFraction * (3 - 2 * yFraction);
    const top = noise[row + column] + (noise[row + nextColumn] - noise[row + column]) * weightX;
    const bottom = noise[nextRow + column] + (noise[nextRow + nextColumn] - noise[nextRow + column]) * weightX;
    return top + (bottom - top) * weightY;
}

export function drawSampleFrame(canvas, frameIndex, cameraIndex) {
    const context = canvas.getContext('2d');
    const width = canvas.width;
    const height = canvas.height;
    const frame = context.createImageData(width, height);
    const cameraOffset = cameraIndex * 97;
    const centers = new Float32Array(width);

    for (let x = 0; x < width; x++) {
        centers[x] = height * .52 + Math.sin(x * .008 + .8) * 23 + Math.sin(x * .018) * 8;
    }

    for (let y = 0; y < height; y++) {
        for (let x = 0; x < width; x++) {
            const distance = (y - centers[x]) / (height * .22);
            const lightSheet = Math.exp(-distance * distance);
            const flowX = x + cameraOffset - frameIndex * (1.1 + lightSheet * 2.4);
            const flowY = y + frameIndex * Math.sin(x * .012) * 1.4;
            const warpX = flowX + (intensityNoise(flowX * .009, flowY * .011) - .5) * 34;
            const warpY = flowY + (intensityNoise(flowX * .012 + 17, flowY * .013) - .5) * 28;

            const broad = intensityNoise(warpX * .035 + 11, warpY * .038);
            const grains = intensityNoise(warpX * .125, warpY * .116);
            const fine = intensityNoise(warpX * .41, warpY * .36 + 33);
            const scatter = intensityNoise(warpX * .25 + 123, warpY * .29);
            const glint = Math.max(0, scatter - .66) * Math.max(0, grains - .33) * 1450;
            const glow = lightSheet * (26 + 38 * broad);
            const luminance = (grains * grains * 110 + broad * 39 + fine * 15 + glint + glow) * (.72 + .35 * broad) - 9;

            const pixel = (y * width + x) * 4;
            frame.data[pixel] = luminance;
            frame.data[pixel + 1] = luminance;
            frame.data[pixel + 2] = luminance;
            frame.data[pixel + 3] = 255;
        }
    }

    context.putImageData(frame, 0, 0);
}
