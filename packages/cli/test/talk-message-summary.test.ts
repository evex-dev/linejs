import { test } from "vite-plus/test";
import assert from "node:assert/strict";
import { TalkMessage, type Client } from "@evex-dev/linejs";
import { talkMessageSummary } from "../src/commands/shared.ts";

test("talk message summaries identify the conversation rather than the recipient", () => {
	const client = { base: { profile: { mid: "u-self" } } } as never as Client;
	const cases = [
		{ to: "u-self", from: "u-peer", toType: "USER", expected: "u-peer" },
		{ to: "u-peer", from: "u-self", toType: "USER", expected: "u-peer" },
		{ to: "u-self", from: "u-peer", toType: 0, expected: "u-peer" },
		{ to: "c-group", from: "u-peer", toType: "GROUP", expected: "c-group" },
		{ to: "c-group", from: "u-self", toType: 2, expected: "c-group" },
		{ to: "r-room", from: "u-peer", toType: "ROOM", expected: "r-room" },
	];
	for (const { to, from, toType, expected } of cases) {
		const message = new TalkMessage({
			client,
			raw: { id: "123", to, from, toType, contentType: "NONE", contentMetadata: {} } as never,
		});
		const summary = talkMessageSummary(message);
		assert.equal(summary.chatMid, expected, `chatMid for ${from} -> ${to}`);
		assert.equal(summary.to, to);
		assert.equal(summary.from, from);
	}
});
