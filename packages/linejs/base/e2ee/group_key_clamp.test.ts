import { assert, test } from "vite-plus/test";
import { Buffer } from "node:buffer";
import crypto from "node:crypto";
import { sharedKey } from "curve25519-js";
import { clampX25519, E2EE, isClampedX25519, x25519Unclamped } from "./mod.ts";

// #301: the LINE apps run X25519 over all 256 bits of a group key without
// clamping. linejs used to register unclamped random group keys, so the apps
// and linejs derived different message keys from the same group key.

const BASE = Buffer.alloc(32);
BASE[0] = 9;

function unclampedKey(): Buffer {
	for (;;) {
		const key = crypto.randomBytes(32);
		if (!isClampedX25519(key)) return key;
	}
}

test("x25519Unclamped — RFC 7748 vector on a clamped scalar", () => {
	const scalar = clampX25519(
		Buffer.from("a546e36bf0527c9d3b16154b82465edd62144c0ac1fc5a18506a2244ba449ac4", "hex"),
	);
	const u = Buffer.from("e6db6867583030db3594c1a424b15f7c726624ec26b3353b10a903a6d0ab1c4c", "hex");
	assert.deepEqual(
		Buffer.from(x25519Unclamped(scalar, u)).toString("hex"),
		"c3da55379de9c6908e94ea4df28d084f32eccf03491c71f754b4075577a28552",
	);
});

test("x25519Unclamped — equals X25519 for clamped keys", () => {
	for (let i = 0; i < 8; i++) {
		const priv = clampX25519(crypto.randomBytes(32));
		const pub = sharedKey(clampX25519(crypto.randomBytes(32)), BASE);
		assert.deepEqual(x25519Unclamped(priv, pub), sharedKey(priv, pub));
	}
});

test("x25519Unclamped — an unclamped key agrees with its unclamped public key", () => {
	const groupKey = unclampedKey();
	const member = clampX25519(crypto.randomBytes(32));
	const memberPub = sharedKey(member, BASE);
	const groupPub = x25519Unclamped(groupKey, BASE);
	const fromGroup = x25519Unclamped(groupKey, memberPub);
	assert.deepEqual(fromGroup, sharedKey(member, groupPub));
	assert.notDeepEqual(fromGroup, sharedKey(groupKey, memberPub));
});

function fakeE2EE(store = new Map<string, string>(), talk: Record<string, unknown> = {}) {
	const base = {
		profile: { mid: "u-self" },
		storage: {
			get: (k: string) => Promise.resolve(store.get(k) ?? null),
			set: (k: string, v: string) => (store.set(k, v), Promise.resolve()),
		},
		talk,
		log() {},
	};
	return new E2EE(base as never);
}

function groupMessage(e2ee: E2EE, secret: Uint8Array, aad: Buffer, text: string): Buffer[] {
	const salt = crypto.randomBytes(16);
	const nonce = crypto.randomBytes(12);
	const gcmKey = e2ee.getSHA256Sum(Buffer.from(secret), salt, "Key");
	const body = e2ee.encryptE2EEMessageV2(Buffer.from(JSON.stringify({ text })), gcmKey, nonce, aad);
	return [salt, body, nonce, Buffer.from([0, 0, 0, 3]), Buffer.from([0, 0, 0, 7])];
}

test("decryptE2EEMessageV2 — an unclamped group key reads both conventions", () => {
	const e2ee = fakeE2EE();
	const groupKey = unclampedKey();
	const senderPub = Buffer.from(sharedKey(clampX25519(crypto.randomBytes(32)), BASE));
	const aad = e2ee.generateAAD("c-group", "u-sender", 3, 7, 2, 0);

	// Sent by a LINE app: the raw 256-bit ladder.
	const fromApp = groupMessage(e2ee, x25519Unclamped(groupKey, senderPub), aad, "app");
	// Sent by linejs before #301: clamped X25519.
	const fromLinejs = groupMessage(e2ee, sharedKey(groupKey, senderPub), aad, "linejs");

	const read = (chunks: Buffer[], isGroupKey: boolean) =>
		e2ee.decryptE2EEMessageV2("c-group", "u-sender", chunks, groupKey, senderPub, 2, 0, isGroupKey)
			.text;
	assert.strictEqual(read(fromApp, true), "app");
	assert.strictEqual(read(fromLinejs, true), "linejs");
	assert.throws(() => read(fromApp, false));
});

test("tryRegisterE2EEGroupKey — registers a clamped group key", async () => {
	const store = new Map<string, string>();
	const self = clampX25519(crypto.randomBytes(32));
	const selfPub = Buffer.from(sharedKey(self, BASE));
	store.set(
		"e2eeKeys:5",
		JSON.stringify({ privKey: self.toString("base64"), pubKey: selfPub.toString("base64") }),
	);
	let registered: { members: string[]; encryptedSharedKeys: Buffer[] } | undefined;
	const e2ee = fakeE2EE(store, {
		getLastE2EEPublicKeys: () => Promise.resolve({ "u-self": { keyId: 5, keyData: selfPub } }),
		registerE2EEGroupKey: (args: typeof registered) => ((registered = args), Promise.resolve({})),
	});

	for (let i = 0; i < 8; i++) {
		await e2ee.tryRegisterE2EEGroupKey("c-group");
		const secret = Buffer.from(e2ee.generateSharedSecret(self, selfPub));
		const decipher = crypto.createDecipheriv(
			"aes-256-cbc",
			e2ee.getSHA256Sum(secret, "Key"),
			e2ee.xor(e2ee.getSHA256Sum(secret, "IV")),
		);
		const groupKey = Buffer.concat([
			decipher.update(registered!.encryptedSharedKeys[0]),
			decipher.final(),
		]);
		assert.isTrue(isClampedX25519(groupKey));
	}
});
