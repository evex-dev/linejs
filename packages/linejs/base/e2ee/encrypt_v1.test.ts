import { assert, test } from "vite-plus/test";
import { Buffer } from "node:buffer";
import crypto from "node:crypto";
import { E2EE } from "./mod.ts";

function makeE2EE() {
	return new E2EE({
		profile: { mid: "u-self" },
		storage: { get: () => Promise.resolve(null), set: () => Promise.resolve() },
		getToType: () => 0,
		log() {},
	} as never);
}

test("encryptE2EETextMessageV1 round-trips through decryptE2EEMessageV1", () => {
	const e2ee = makeE2EE();
	const priv = crypto.randomBytes(32);
	const pub = crypto.randomBytes(32);
	const secret = Buffer.from(e2ee.generateSharedSecret(priv, pub));

	const chunks = e2ee.encryptE2EETextMessageV1(11, 22, secret, "測試 hello");
	assert.deepEqual(chunks.length, 5);
	assert.deepEqual(chunks[0].length, 8);
	assert.deepEqual(chunks[2].length, 16);

	const decrypted = e2ee.decryptE2EEMessageV1(chunks, priv, pub);
	assert.deepEqual(decrypted.text, "測試 hello");
});
