import { assert, test } from "vite-plus/test";
import { assertRejects } from "../../../test/assert.ts";
import { SquareMessage } from "./square.ts";
import { InternalError } from "../../../base/core/mod.ts";
import type { Client } from "../../client.ts";

// `isMyMessage` is an async *method*, but `unsend()` tested it as a property
// — a function object is always truthy, so the ownership guard never fired.
test("unsend rejects messages that are not mine", async () => {
	const client = {
		base: {
			profile: { mid: "u-self" },
			square: {
				async getSquareChat() {
					return { squareChatMember: { squareMemberMid: "u-owner" } };
				},
				unsendMessage() {
					throw new Error("must not be called");
				},
			},
		},
	} as never as Client;
	const msg = new SquareMessage({
		client,
		raw: {
			message: {
				id: "sq-1",
				to: "sq-chat",
				from: "u-other",
				toType: "SQUARE",
				contentType: "NONE",
				contentMetadata: {},
				text: "hi",
				createdTime: 0,
			},
			fromType: "USER",
		} as never,
	});

	await assertRejects(
		() => msg.unsend(),
		TypeError,
		"Cannot unsend the message which is not yours.",
	);
});

function captureSquareSend() {
	const sent: Record<string, unknown>[] = [];
	const client = {
		base: {
			square: {
				sendMessage(opts: Record<string, unknown>) {
					sent.push(opts);
					return Promise.resolve({});
				},
			},
		},
	} as never as Client;
	const msg = new SquareMessage({
		client,
		raw: {
			message: {
				id: "sq-1",
				to: "sq-chat",
				from: "p-other",
				toType: "SQUARE",
				contentType: "NONE",
				contentMetadata: {},
				text: "hi",
				createdTime: 0,
			},
			fromType: "SQUARE_MEMBER",
		} as never,
	});
	return { msg, sent };
}

// send() defaulted relatedMessageId to this message, so every send was a
// reply. reply() is the way to quote it.
test("send sends a plain message unless a reply target is given", async () => {
	const { msg, sent } = captureSquareSend();

	await msg.send("hello");
	await msg.send({ text: "hello", relatedMessageId: "sq-0" });
	await msg.reply("hello");

	assert.deepEqual(
		sent.map((opts) => opts.relatedMessageId),
		[undefined, "sq-0", "sq-1"],
	);
	assert.deepEqual(
		sent.map((opts) => opts.squareChatMid),
		["sq-chat", "sq-chat", "sq-chat"],
	);
});

function directMedia(
	response: Response,
	previewUrl = "https://example.invalid/preview?token=test",
) {
	const urls: string[] = [];
	const client = {
		base: {
			fetch(url: string) {
				urls.push(url);
				return Promise.resolve(response);
			},
		},
	} as unknown as Client;
	const msg = new SquareMessage({
		client,
		raw: {
			message: {
				contentType: "IMAGE",
				contentMetadata: {
					DOWNLOAD_URL: "https://example.invalid/original?token=test",
					...(previewUrl ? { PREVIEW_URL: previewUrl } : {}),
				},
			},
		} as never,
	});
	return { msg, urls };
}

for (const preview of [false, true]) {
	for (const status of [403, 404, 410, 429, 503]) {
		test(`getData rejects HTTP ${status} for a direct ${preview ? "preview" : "download"} URL`, async () => {
			const response = new Response("<html>signed-url=test</html>", { status });
			const { msg, urls } = directMedia(response);
			const error = await assertRejects(() => msg.getData(preview), InternalError);
			assert.strictEqual(error.name, "ObsError");
			assert.strictEqual(error.data.status, status);
			assert.strictEqual(error.message, `Message data download failed: HTTP ${status}`);
			assert.strictEqual(response.bodyUsed, false);
			assert.deepEqual(urls, [
				`https://example.invalid/${preview ? "preview" : "original"}?token=test`,
			]);
		});
	}

	test(`getData preserves a successful direct ${preview ? "preview" : "download"}`, async () => {
		const bytes = new Uint8Array([1, 2, 3]);
		const { msg, urls } = directMedia(
			new Response(bytes, { headers: { "content-type": "image/png" } }),
		);
		const blob = await msg.getData(preview);
		assert.strictEqual(blob.type, "image/png");
		assert.deepEqual(new Uint8Array(await blob.arrayBuffer()), bytes);
		assert.deepEqual(urls, [
			`https://example.invalid/${preview ? "preview" : "original"}?token=test`,
		]);
	});
}

test("getData rejects a requested direct preview with no preview URL", async () => {
	const { msg, urls } = directMedia(new Response("unused"), "");
	const error = await assertRejects(() => msg.getData(true), InternalError);
	assert.strictEqual(error.name, "ObsError");
	assert.strictEqual(error.message, "Message preview URL is missing");
	assert.deepEqual(urls, []);
});
