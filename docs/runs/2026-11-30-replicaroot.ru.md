# 2026-11-30: кнопка Scan и Change folder реплики (этап 5, лаборатория)

План: hqcluster3 `docs/RCM_UI_REPLICA_SCAN_ROOT_PLAN.ru.md`, раздел 7
(стенд). Тест: `tests/replicaroot.py` (`tb.py test replicaroot`), описание
в `docs/tests.md`.

## Итог

**HQbird 4.0 и 5.0: 26 из 26 проверок прошли** (третий прогон, после двух
исправлений ниже).

| № | Сценарий плана | 4.0 | 5.0 |
|---|---|---|---|
| 1 | Turn to normal для 2 баз → dry run Scan: 2 `ORPHANED` → Scan | PASS | PASS |
| 2 | Базы в Orphaned databases (kind `excluded`), `LAGGING` нет | PASS | PASS |
| 3 | Restart Firebird: в `firebird.log` нет "Database is not in the replica mode" | PASS | PASS |
| 4 | Remove в Orphaned databases: записи забыты, файлы `.FDB` на месте | PASS (после исправления 1) | PASS (после исправления 1) |
| 5 | Change folder на пустую папку при живой копии: копия остаётся, после рестарта применяет сегменты, строки равны | PASS | PASS |
| 5 | Reinit базы без копии на узле идёт в новую папку; reinit оставшейся копии — на прежнее место | PASS (после исправления 2) | PASS (после исправления 2) |
| 6 | Вложенная папка с рабочей базой: Preview называет её (`not_replica_files`), предупреждение `nested`, Apply отказан (`root_change_refused`) | PASS | PASS |

Ещё проверено: Apply без галочки — `409 ack_required`; Change folder
обратно в `/databases/replica` (вне теста, через тот же API) — 2 копии
остаются, `ORPHANED` нет.

## Найдено и исправлено

1. **Remove после Turn to normal не работал** (оба движка). RCM удалял
   сегменты, но узел отказывал в забывании записи: `409 still_managed`
   ("database file is still in the managed scan set"). Проверка забывания
   сканировала корень и видела файл, но не учитывала маркер turn-to-normal,
   по которому scansync этот файл пропускает. Исправление: hqcluster-node
   ff55cbf (проверка пропускает файлы, которые исключает scansync), тест
   `TestForgetTurnedToNormalFileUnderTheRoot`. Это путь banco1: Turn to
   normal → Scan → Remove.
2. **Подсказка Change folder была неточной.** Текст "New reinits create
   their copies in the new folder" — но reinit копии, которая осталась в
   старой папке, пересоздаёт её на прежнем месте (та же запись, следующее
   поколение). В новую папку идёт только reinit базы, у которой нет копии
   на узле. Поведение узла верное (нет второй копии, запись не теряется).
   Исправлен текст: hqcluster3 0b240ac (6 языков, `docs/rcm.md`, план),
   hqcluster-node 9dec61d (руководство, глава 4).

Замечание: на 4.0 сразу после reinit копия на мгновение показала
`NEEDS_REINIT`; через несколько секунд — `IN_SYNC`, строки равны. В логе
узла — обычное размещение и рестарт.

## Сборки и стенды

- Узел 2027.5.18.2 (hqcluster-node ff55cbf, protocol minor 36), RCM
  2027.5.18.2 (hqcluster3 0b240ac), fbagent из `state/dist-rr40`. Первые
  два прогона: узел 2027.5.18.1 (5eaa0f7, minor 35) и RCM a510d8d.
- Две временные пары LXD (`jammy`, 2 CPU / 3 GiB): HQbird 4.0 и HQbird
  5.0, мастер + RCM и реплика. 2 тестовые базы (`dbs.count` 2).
- Стенд: `hosts prepare`, `install --source local --new-certs`,
  `dbs prepare`, `loadgen deploy --from local`.

## Прогоны

| Прогон | Узел / RCM | Итог |
|---|---|---|
| 1 | 5eaa0f7 / a510d8d | Remove: `still_managed`; тест остановился на нагрузке (fb-loadgen не был установлен) |
| 2 | ff55cbf / a510d8d | 24/25: reinit оставшейся копии пошёл на прежнее место (ожидание теста было неверным) |
| 3 | ff55cbf / 0b240ac | 26/26 на 4.0 и 5.0 |
