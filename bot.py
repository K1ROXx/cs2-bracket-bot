import asyncio
import json
import math
import os
import random
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

STATE_FILE = Path("bracket_bot_state.json")

DEFAULT_TEAMS_8 = [
    "NAVI", "FaZe", "G2", "Vitality",
    "Spirit", "MOUZ", "Liquid", "Astralis",
]

CS2_MAPS = ["Mirage", "Inferno", "Nuke", "Ancient", "Anubis", "Dust2", "Vertigo"]


@dataclass
class Match:
    match_id: str
    round_num: int
    match_idx: int
    team_a: Optional[str]
    team_b: Optional[str]
    score_a: int = 0
    score_b: int = 0
    best_of: int = 1
    maps: List[str] = field(default_factory=list)
    winner: Optional[str] = None


@dataclass
class Tournament:
    title: str
    rounds: List[List[Match]]

    @classmethod
    def create(cls, title: str, teams: List[str], shuffle: bool = True) -> "Tournament":
        n = len(teams)
        if n not in (4, 8, 16):
            raise ValueError("Нужно 4, 8 или 16 команд.")

        pool = teams[:]
        if shuffle:
            random.shuffle(pool)

        total_rounds = int(math.log2(n))
        rounds: List[List[Match]] = []

        r1: List[Match] = []
        for i in range(0, n, 2):
            idx = i // 2
            r1.append(
                Match(
                    match_id=f"R1-M{idx + 1}",
                    round_num=1,
                    match_idx=idx,
                    team_a=pool[i],
                    team_b=pool[i + 1],
                    best_of=1,
                )
            )
        rounds.append(r1)

        for r in range(2, total_rounds + 1):
            prev_count = len(rounds[-1])
            matches: List[Match] = []
            for idx in range(prev_count // 2):
                bo = 5 if r == total_rounds else 3
                matches.append(
                    Match(
                        match_id=f"R{r}-M{idx + 1}",
                        round_num=r,
                        match_idx=idx,
                        team_a=None,
                        team_b=None,
                        best_of=bo,
                    )
                )
            rounds.append(matches)

        return cls(title=title, rounds=rounds)

    def set_result(
        self,
        round_num: int,
        match_idx: int,
        score_a: int,
        score_b: int,
        maps: Optional[List[str]] = None,
    ) -> None:
        match = self.rounds[round_num - 1][match_idx]
        if not match.team_a or not match.team_b:
            raise ValueError("Оба участника матча ещё не определены.")
        if score_a == score_b:
            raise ValueError("Ничья в сетке на выбывание недопустима.")

        match.score_a = score_a
        match.score_b = score_b
        match.maps = maps if maps else [random.choice(CS2_MAPS)]
        match.winner = match.team_a if score_a > score_b else match.team_b

        if round_num < len(self.rounds):
            next_match = self.rounds[round_num][match_idx // 2]
            if match_idx % 2 == 0:
                next_match.team_a = match.winner
            else:
                next_match.team_b = match.winner

    def champion(self) -> Optional[str]:
        return self.rounds[-1][0].winner

    def format_text(self) -> str:
        lines = [f"🏆 <b>{self.title}</b>"]
        total_rounds = len(self.rounds)
        for r_idx, matches in enumerate(self.rounds, start=1):
            label = "ФИНАЛ" if r_idx == total_rounds else f"РАУНД {r_idx}"
            lines.append(f"\n<b>[{label}]</b>")
            for m in matches:
                a = m.team_a or "TBD"
                b = m.team_b or "TBD"
                done = " ✅" if m.winner else ""
                maps_part = f" <i>({', '.join(m.maps)})</i>" if m.maps else ""
                lines.append(
                    f"• <code>{m.match_id}</code> [BO{m.best_of}]: "
                    f"<b>{a}</b> {m.score_a}:{m.score_b} <b>{b}</b>{maps_part}{done}"
                )
        champ = self.champion()
        if champ:
            lines.append(f"\n🥇 Чемпион: <b>{champ}</b>")
        return "\n".join(lines)


class ScoreStates(StatesGroup):
    waiting_score = State()


class Storage:
    def __init__(self, path: Path):
        self.path = path
        self.data: Dict[str, dict] = self._load()

    def _load(self) -> Dict[str, dict]:
        if not self.path.exists():
            return {}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def save(self) -> None:
        self.path.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def get_tournament(self, chat_id: int) -> Optional[Tournament]:
        raw = self.data.get(str(chat_id))
        if not raw:
            return None
        rounds = [[Match(**m) for m in r] for r in raw["rounds"]]
        return Tournament(title=raw["title"], rounds=rounds)

    def set_tournament(self, chat_id: int, tournament: Tournament) -> None:
        self.data[str(chat_id)] = {
            "title": tournament.title,
            "rounds": [[asdict(m) for m in r] for r in tournament.rounds],
        }
        self.save()


storage = Storage(STATE_FILE)
router = Router()


def matches_keyboard(tournament: Tournament) -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = []
    for r_matches in tournament.rounds:
        row: List[InlineKeyboardButton] = []
        for m in r_matches:
            ready = bool(m.team_a and m.team_b)
            text = f"{m.match_id} ({m.score_a}:{m.score_b})" if ready else f"{m.match_id} (TBD)"
            cb = f"pick:{m.round_num}:{m.match_idx}" if ready else "noop"
            row.append(InlineKeyboardButton(text=text, callback_data=cb))
        rows.append(row)
    rows.append([InlineKeyboardButton(text="🔄 Обновить сетку", callback_data="refresh")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(
        "🎮 <b>CS2 Bracket Bot</b>\n\n"
        "Команды:\n"
        "• /new [4|8|16] [Название] — создать сетку\n"
        "• /bracket — показать сетку и кнопки счёта\n"
        "• /score R1-M1 13:9 Mirage,Inferno — обновить счёт командой\n\n"
        "Также счёт можно обновить через кнопки под сеткой."
    )


@router.message(Command("new"))
async def cmd_new(message: Message) -> None:
    parts = (message.text or "").split(maxsplit=2)
    size = 8
    title = "CS2 Cup"
    if len(parts) >= 2 and parts[1].isdigit():
        size = int(parts[1])
    if len(parts) == 3:
        title = parts[2].strip()

    if size not in (4, 8, 16):
        await message.answer("Размер сетки должен быть 4, 8 или 16.")
        return

    if size == 4:
        teams = DEFAULT_TEAMS_8[:4]
    elif size == 8:
        teams = DEFAULT_TEAMS_8[:]
    else:
        teams = DEFAULT_TEAMS_8 + [
            "ENCE", "HEROIC", "Cloud9", "FURIA",
            "VP", "BIG", "Complexity", "NIP",
        ]

    tournament = Tournament.create(title=title, teams=teams, shuffle=True)
    storage.set_tournament(message.chat.id, tournament)
    await message.answer(
        tournament.format_text(),
        reply_markup=matches_keyboard(tournament),
    )


@router.message(Command("bracket"))
async def cmd_bracket(message: Message) -> None:
    tournament = storage.get_tournament(message.chat.id)
    if not tournament:
        await message.answer("Сетка ещё не создана. Используйте /new 8 CS2 Cup")
        return
    await message.answer(
        tournament.format_text(),
        reply_markup=matches_keyboard(tournament),
    )


@router.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery) -> None:
    await callback.answer("Команды этого матча ещё не определены.", show_alert=False)


@router.callback_query(F.data == "refresh")
async def cb_refresh(callback: CallbackQuery) -> None:
    tournament = storage.get_tournament(callback.message.chat.id)
    if not tournament:
        await callback.answer("Нет активной сетки.", show_alert=True)
        return
    await callback.message.edit_text(
        tournament.format_text(),
        reply_markup=matches_keyboard(tournament),
    )
    await callback.answer("Обновлено")


@router.callback_query(F.data.startswith("pick:"))
async def cb_pick_match(callback: CallbackQuery, state: FSMContext) -> None:
    _, r_str, m_str = callback.data.split(":")
    round_num, match_idx = int(r_str), int(m_str)
    tournament = storage.get_tournament(callback.message.chat.id)
    if not tournament:
        await callback.answer("Нет активной сетки.", show_alert=True)
        return

    match = tournament.rounds[round_num - 1][match_idx]
    await state.set_state(ScoreStates.waiting_score)
    await state.update_data(round_num=round_num, match_idx=match_idx)
    await callback.message.answer(
        f"Введите счёт для <b>{match.match_id}</b> "
        f"(<b>{match.team_a}</b> vs <b>{match.team_b}</b>)\n"
        "Формат: <code>13:9</code> или <code>2:1 Mirage,Inferno</code>"
    )
    await callback.answer()


@router.message(ScoreStates.waiting_score)
async def process_score_input(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    round_num = data["round_num"]
    match_idx = data["match_idx"]
    tournament = storage.get_tournament(message.chat.id)
    if not tournament:
        await state.clear()
        return

    try:
        score_a, score_b, maps = _parse_score_message(message.text or "")
        tournament.set_result(round_num, match_idx, score_a, score_b, maps)
    except ValueError as exc:
        await message.answer(f"Ошибка: {exc}. Попробуйте снова, например: <code>13:9</code>")
        return

    storage.set_tournament(message.chat.id, tournament)
    await state.clear()
    await message.answer(
        tournament.format_text(),
        reply_markup=matches_keyboard(tournament),
    )


@router.message(Command("score"))
async def cmd_score(message: Message) -> None:
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 3:
        await message.answer("Формат: <code>/score R1-M1 13:9 Mirage,Inferno</code>")
        return

    match_code = parts[1].upper()
    tournament = storage.get_tournament(message.chat.id)
    if not tournament:
        await message.answer("Нет активной сетки. Создайте её через /new.")
        return

    target: Optional[Match] = None
    for r_matches in tournament.rounds:
        for m in r_matches:
            if m.match_id == match_code:
                target = m
                break

    if not target:
        await message.answer(f"Матч <code>{match_code}</code> не найден.")
        return

    try:
        score_a, score_b, maps = _parse_score_message(parts[2])
        tournament.set_result(target.round_num, target.match_idx, score_a, score_b, maps)
    except ValueError as exc:
        await message.answer(f"Ошибка: {exc}")
        return

    storage.set_tournament(message.chat.id, tournament)
    await message.answer(
        tournament.format_text(),
        reply_markup=matches_keyboard(tournament),
    )


def _parse_score_message(raw: str) -> tuple[int, int, List[str]]:
    chunks = raw.strip().split(maxsplit=1)
    score_part = chunks[0]
    if ":" not in score_part:
        raise ValueError("укажите счёт через двоеточие, например 13:9")
    a_s, b_s = score_part.split(":", 1)
    score_a, score_b = int(a_s), int(b_s)
    maps = [x.strip() for x in chunks[1].split(",") if x.strip()] if len(chunks) == 2 else []
    return score_a, score_b, maps


async def main() -> None:
    token = os.environ.get("BOT_TOKEN")
    if not token:
        raise RuntimeError("Не задана переменная окружения BOT_TOKEN.")

    bot = Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
