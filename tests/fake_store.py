"""A fake session store of Claude Code."""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from gustav_claude_server.catalogue import ChatInfo, ChatNotFoundError, ChatStoreError

T0 = datetime(2026, 11, 16, 10, 0, 0, tzinfo=UTC)


class FakeChatStore:
    """A ChatStore in memory. The same contract as SdkChatStore.

    ``chats[x].tag`` is the tag in the tail of the file. ``file_tags[x]`` is the last tag of the
    whole file. A test that sets only ``chats[x].tag`` to None pushes the tag out of the tail.
    """

    def __init__(self) -> None:
        self.chats: dict[str, ChatInfo] = {}
        self.file_tags: dict[str, str | None] = {}
        self.tags_written: list[tuple[str, str]] = []
        self.cleared: list[str] = []                        # the chats whose tag was cleared
        self.file_reads: list[str] = []                     # the calls of read_file_tag
        self.deleted: list[str] = []
        self.tag_error: ChatStoreError | None = None
        self.clear_error: ChatStoreError | None = None      # tag_chat with None raises it
        self.tag_errors: dict[str, ChatStoreError] = {}     # tag_chat of this chat raises the error
        self.projects_deleted: list[str] = []              # the folders of delete_project
        self.delete_error: ChatStoreError | None = None
        self.delete_gate: asyncio.Event | None = None      # delete_chat waits for this event
        self.tag_gate: asyncio.Event | None = None         # tag_chat waits for this event

    def add(self, cwd: Path | str, *, tag: str | None = None, title: str | None = "a chat",
            modified: datetime = T0, created: datetime | None = T0, chat_id: str | None = None) -> str:
        chat_id = chat_id or str(uuid.uuid4())
        self.chats[chat_id] = ChatInfo(session_id=chat_id, cwd=str(cwd), tag=tag, title=title,
                                       created_at=created, last_modified=modified)
        self.file_tags[chat_id] = tag
        return chat_id

    def push_out_tag(self, chat_id: str) -> None:
        """Claude Code wrote more than 64 KB after the tag: the tail of the file has no tag."""
        self.chats[chat_id] = replace(self.chats[chat_id], tag=None)

    async def list_chats(self) -> list[ChatInfo]:
        return list(self.chats.values())

    async def get_chat(self, session_id: str) -> ChatInfo | None:
        return self.chats.get(session_id)

    async def tag_chat(self, session_id: str, tag: str | None) -> None:
        if self.tag_gate is not None:
            await self.tag_gate.wait()
        if self.tag_error is not None:
            raise self.tag_error
        if tag is None and self.clear_error is not None:
            raise self.clear_error
        if session_id in self.tag_errors:
            raise self.tag_errors[session_id]
        chat = self.chats.get(session_id)
        if chat is None:
            raise ChatNotFoundError(session_id)
        # The SDK appends a line to the chat file: its time changes.
        self.chats[session_id] = replace(chat, tag=tag, last_modified=chat.last_modified + timedelta(milliseconds=1))
        self.file_tags[session_id] = tag
        if tag is None:
            self.cleared.append(session_id)
        else:
            self.tags_written.append((session_id, tag))

    async def read_file_tag(self, session_id: str) -> str | None:
        self.file_reads.append(session_id)
        return self.file_tags.get(session_id) if session_id in self.chats else None

    async def delete_chat(self, session_id: str) -> None:
        if self.delete_gate is not None:
            await self.delete_gate.wait()
        if self.delete_error is not None:
            raise self.delete_error
        if self.chats.pop(session_id, None) is not None:
            self.file_tags.pop(session_id, None)
            self.deleted.append(session_id)

    async def delete_project(self, folder: str) -> None:
        if self.delete_error is not None:
            raise self.delete_error
        self.projects_deleted.append(folder)
