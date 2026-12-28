import { assert, test } from "vite-plus/test";
import { packetizeVideoFrame, parseVideoPayload, VideoFrameAssembler } from "./video.ts";
import { decodeNativeSetupOffer, packNativeSetupOffer } from "./schema.ts";

const frame = (size: number) => Uint8Array.from({ length: size }, (_, i) => i & 255);
const hex = (text: string) => Uint8Array.from(text.split(" "), (v) => Number.parseInt(v, 16));
const rtp = (payload: Uint8Array, seq: number, timestamp = 90) => ({
	payload,
	seq: seq & 0xffff,
	timestamp,
});

test("descriptors match the shapes documented for the Android library", () => {
	// Picture id 0x1234, resolution class 1, followed by the 3-byte length of 4 bytes.
	const [key] = packetizeVideoFrame(frame(4), true, 0x1234);
	assert.deepEqual(key.subarray(0, 8), hex("be 12 34 00 22 03 01 00"));
	const [delta] = packetizeVideoFrame(frame(4), false, 0x1234);
	assert.deepEqual(delta.subarray(0, 11), hex("fe 12 34 00 03 01 00 02 03 01 00"));
	const [, middle, last] = packetizeVideoFrame(frame(2500), true, 0x1234);
	assert.deepEqual(middle.subarray(0, 3), hex("80 12 34"));
	assert.deepEqual(last.subarray(0, 3), hex("84 12 34"));
});

test("a non-zero layer byte is accepted", () => {
	const [payload] = packetizeVideoFrame(frame(8), true, 1);
	payload[3] = 0x22;
	assert.equal(parseVideoPayload(payload).frameBytes, 8);
});

test("frames are rebuilt from reordered fragments across a sequence wrap", () => {
	const data = frame(3500);
	const payloads = packetizeVideoFrame(data, true, 9);
	const assembler = new VideoFrameAssembler();
	const results = [2, 0, 3, 1].map((i) => assembler.push(rtp(payloads[i], 0xfffe + i)));
	assert.deepEqual(results.at(-1)?.data, data);
});

test("after a lost picture only a key frame restarts the stream", () => {
	const assembler = new VideoFrameAssembler();
	const one = (key: boolean, seq: number) =>
		assembler.push(rtp(packetizeVideoFrame(frame(8), key, seq)[0], seq, seq * 3000));
	assert.isUndefined(one(false, 1));
	assert.isOk(one(true, 2));
	assert.isOk(one(false, 3));
	assert.isUndefined(one(false, 5));
	assert.isUndefined(one(false, 6));
	assert.isOk(one(true, 7));
});

test("the video offer enables the V stream and leaves the audio offer alone", () => {
	const material = {
		mediaPubKey: new Uint8Array(33).fill(2),
		mediaKeyId: 1,
		mediaNonce: new Uint8Array(16),
		mediaSecret: new Uint8Array(30),
	};
	const video = (offer: Uint8Array) =>
		decodeNativeSetupOffer(offer).media.find((m) => m.name === "V");
	assert.deepEqual(
		packNativeSetupOffer(material),
		packNativeSetupOffer(material, { video: false }),
	);
	assert.equal(video(packNativeSetupOffer(material))?.enabled, 0);
	assert.equal(video(packNativeSetupOffer(material, { video: true }))?.enabled, 1);
});
