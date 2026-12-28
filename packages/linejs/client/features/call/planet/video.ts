// VP8 video over PLANET RTP, as sent in LINE one-to-one calls.
//
// LINE does not use the RFC 7741 VP8 payload format. Each RTP payload starts
// with an "EVS3" picture descriptor:
//
//   flags, picture id (16-bit BE),
//   [layer byte, then reference bytes while the low bit is set],
//   [properties: bit 5 key frame, bits 1-4 resolution class, bit 0 extensions]
//
// and the first fragment of a picture adds a 3-byte length (N + 3, as groups of
// 2, 8 and 8 bits, least significant first). The descriptor shapes are those
// documented for LINE's native library by the Avernella project.

export interface EncodedVideoFrame {
	/** One complete raw VP8 frame (no IVF or RTP framing). */
	data: Uint8Array;
	key: boolean;
	/** 90 kHz clock. */
	timestamp: number;
}

const FLAG_PICTURE_ID = 0x80;
const FLAG_REFERENCES = 0x40;
const FLAG_LAYER = 0x20;
const FLAG_START = 0x08;
const FLAG_END = 0x04;
const FLAG_PROPERTIES = 0x02;

const FRAGMENT_BYTES = 1000;
/** The length field has 18 bits and counts 3 extra bytes. */
export const MAX_VIDEO_FRAME_BYTES = 0x3ffff - 3;

/** Split one VP8 frame into RTP payloads. The last one takes the RTP marker. */
export function packetizeVideoFrame(
	data: Uint8Array,
	key: boolean,
	pictureId: number,
): Uint8Array[] {
	if (data.length === 0 || data.length > MAX_VIDEO_FRAME_BYTES) {
		throw new Error("invalid video frame size");
	}
	const id = [(pictureId >>> 8) & 0xff, pictureId & 0xff];
	const length = data.length + 3;
	const lengthBytes = [length & 3, (length >>> 2) & 0xff, (length >>> 10) & 0xff];
	const count = Math.ceil(data.length / FRAGMENT_BYTES);
	return Array.from({ length: count }, (_, i) => {
		const end = i === count - 1 ? FLAG_END : 0;
		const header =
			i > 0
				? [FLAG_PICTURE_ID | end, ...id]
				: key
					? [0xba | end, ...id, 0x00, 0x22, ...lengthBytes]
					: [0xfa | end, ...id, 0x00, 0x03, 0x01, 0x00, 0x02, ...lengthBytes];
		const body = data.subarray(i * FRAGMENT_BYTES, (i + 1) * FRAGMENT_BYTES);
		const payload = new Uint8Array(header.length + body.length);
		payload.set(header);
		payload.set(body, header.length);
		return payload;
	});
}

export interface VideoFragment {
	pictureId: number;
	start: boolean;
	end: boolean;
	key: boolean;
	/** Declared frame size; only on the first fragment. */
	frameBytes?: number;
	body: Uint8Array;
}

export function parseVideoPayload(payload: Uint8Array): VideoFragment {
	let offset = 0;
	const byte = () => {
		if (offset >= payload.length) throw new Error("truncated video descriptor");
		return payload[offset++];
	};
	const flags = byte();
	if (!(flags & FLAG_PICTURE_ID)) throw new Error("video descriptor without picture id");
	const pictureId = (byte() << 8) | byte();
	if (flags & FLAG_LAYER) {
		// Official clients send non-zero layer bits here, so accept any value.
		byte();
		if (flags & FLAG_REFERENCES) while (byte() & 1);
	}
	let key = false;
	if (flags & FLAG_PROPERTIES) {
		const properties = byte();
		key = !!(properties & 0x20);
		if (properties & 1) {
			// type, length (high bit marks the last record), value
			let last = false;
			while (!last) {
				byte();
				const length = byte();
				last = !!(length & 0x80);
				offset += length & 0x7f;
			}
		}
	}
	const start = !!(flags & FLAG_START);
	let frameBytes: number | undefined;
	if (start) {
		frameBytes = ((byte() & 3) | (byte() << 2) | (byte() << 10)) - 3;
	}
	if (offset >= payload.length) throw new Error("empty video fragment");
	return {
		pictureId,
		start,
		end: !!(flags & FLAG_END),
		key,
		frameBytes,
		body: payload.subarray(offset),
	};
}

interface Picture {
	fragments: Map<number, VideoFragment>;
}

/**
 * Rebuild frames from decrypted RTP, tolerating reordering inside a picture.
 * After a lost picture it waits for the next key frame.
 */
export class VideoFrameAssembler {
	#pictures = new Map<number, Picture>();
	#lastSequence?: number;

	clear(): void {
		this.#pictures.clear();
		this.#lastSequence = undefined;
	}

	push(packet: {
		payload: Uint8Array;
		seq: number;
		timestamp: number;
	}): EncodedVideoFrame | undefined {
		const fragment = parseVideoPayload(packet.payload);
		let picture = this.#pictures.get(packet.timestamp);
		if (!picture) {
			picture = { fragments: new Map() };
			this.#pictures.set(packet.timestamp, picture);
			// Bound memory when fragments never complete.
			if (this.#pictures.size > 4) {
				this.#pictures.delete(this.#pictures.keys().next().value!);
			}
		}
		picture.fragments.set(packet.seq, fragment);
		if (picture.fragments.size > 512) {
			this.#pictures.delete(packet.timestamp);
			return;
		}

		const first = [...picture.fragments].find(([, f]) => f.start);
		if (!first) return;
		const [firstSequence, head] = first;
		const parts: Uint8Array[] = [];
		let sequence = firstSequence;
		for (;;) {
			const part = picture.fragments.get(sequence);
			if (!part || part.pictureId !== head.pictureId) return;
			parts.push(part.body);
			if (part.end) break;
			sequence = (sequence + 1) & 0xffff;
		}
		this.#pictures.delete(packet.timestamp);

		const bytes = parts.reduce((total, part) => total + part.length, 0);
		const follows =
			this.#lastSequence !== undefined && firstSequence === ((this.#lastSequence + 1) & 0xffff);
		if (bytes !== head.frameBytes || (!head.key && !follows)) {
			this.#lastSequence = undefined;
			return;
		}
		this.#lastSequence = sequence;
		const data = new Uint8Array(bytes);
		let offset = 0;
		for (const part of parts) {
			data.set(part, offset);
			offset += part.length;
		}
		return { data, key: head.key, timestamp: packet.timestamp };
	}
}
