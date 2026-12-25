import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ChevronRight, Search, Inbox } from "lucide-react";
import {
  client,
  useAction,
  request,
  stamp,
  short,
  money,
  Badge,
  Empty,
  Notice,
  Loading,
  Modal,
} from "./shared";
const sets = {
  payments: "Платежи",
  runs: "Сверки",
  items: "Расхождения",
  events: "Вебхуки",
  refunds: "Возвраты",
  jobs: "Задания",
  commands: "Оплаты",
};
type Section = keyof typeof sets;
type Row = Record<string, string | number | null | boolean | object>;
type Data = Record<Section, Row[]>;
const scanNames: Record<string, string> = {
  incremental: "Изменения",
  stuck: "Долгое ожидание",
  full: "Полная сверка",
};
function title(t: Section, r: Row) {
  const id = short(String(r.id || r.event_id));
  switch (t) {
    case "payments":
      return r.email + " · #" + id;
    case "runs":
      return scanNames[String(r.mode)] + " #" + id;
    case "items":
      return (
        r.kind + " · #" + short(String(r.payment_id || r.provider_payment_id))
      );
    case "events":
      return "Событие #" + id + " · v" + r.provider_version;
    case "refunds":
      return "Возврат #" + id;
    case "jobs":
      return r.kind + " · #" + id;
    case "commands":
      return (
        "Заказ #" + short(String(r.order_id)) + " · FIFO № " + r.sequence_no
      );
  }
}
function note(t: Section, r: Row) {
  if (t === "runs")
    return (
      "Проверено " +
      r.checked_count +
      " · Расхождений " +
      r.discrepancy_count +
      " · Восстановлено " +
      r.recovered_count +
      " · Ошибок " +
      r.error_count
    );
  if (t === "events") return "Доставок " + r.deliveries;
  if (t === "jobs")
    return (
      "Попыток " + r.attempt_count +
      (r.manual_retry_count ? " · Перезапусков " + r.manual_retry_count : "") +
      (r.has_error ? " · Ошибка" : "")
    );
  if (t === "items" && r.repair_job_id)
    return "Задание #" + short(String(r.repair_job_id));
  if (t === "payments")
    return (
      (r.credit_source === "reconciliation"
        ? "Восстановлено сверкой"
        : r.credit_source === "webhook"
          ? "Вебхук"
          : "") + (r.provider_status ? " · " + r.provider_status : "")
    );
  return String(r.error_code || r.rejection_reason || "");
}
export default function Admin() {
  const [tab, go] = useState<Section>("payments"),
    [search, set] = useState(""),
    [id, show] = useState("");
  const retry = useAction(
    () => request("/api/admin/jobs/" + id + "/retry", {}),
    () => client.invalidateQueries({ queryKey: ["admin"] }),
  );
  const {
    data: d,
    error,
    isPending,
  } = useQuery({
    queryKey: ["admin"],
    queryFn: () => request<Data>("/api/admin"),
    refetchInterval: 4000,
  });
  if (isPending) return <Loading />;
  if (!d) return <Notice error={error} />;
  const rows = d[tab].filter(
    (r) =>
      !search || JSON.stringify(r).toLowerCase().includes(search.toLowerCase()),
  );
  const item = d[tab].find((r) => (r.id || r.event_id) === id);
  const related =
    tab === "runs"
      ? d.items.filter((x) => x.run_id === id)
      : tab === "payments"
        ? [...d.items, ...d.events, ...d.refunds].filter(
            (x) => x.payment_id === id,
          )
        : [];
  const restored = d.payments.filter(
    (p) => p.credit_source === "reconciliation",
  );
  const blocked = d.jobs.filter((j) => j.command_status === "manual_review");
  return (
    <>
      <div className="page-title">
        <h1>Сверка платежей</h1>
      </div>
      <Notice error={error} />
      {blocked.length > 0 && (
        <div className="notice flex-wrap" role="alert">
          Оплаты приостановлены. Проверьте списания по кошелькам
          {blocked.map((job) => (
            <button
              key={String(job.id)}
              className="underline"
              onClick={() => {
                go("jobs");
                set("");
                show(String(job.id));
              }}
            >
              #{short(String(job.wallet_id))}
            </button>
          ))}
        </div>
      )}
      <div className="metrics grid sm:grid-cols-3 gap-3">
        <div className="card">
          <small>Всего пополнений</small>
          <h2>{d.payments.length}</h2>
        </div>
        <div className="card">
          <small>Восстановлено · {restored.length}</small>
          <h2>
            {money(restored.reduce((s, p) => s + Number(p.credit_cents), 0))}
          </h2>
        </div>
        <div className="card">
          <small>Последний запуск</small>
          <h2>{stamp(String(d.runs[0]?.started_at || ""))}</h2>
        </div>
      </div>
      <section className="card history">
        <div className="tabs">
          {Object.entries(sets).map(([k, label]) => (
            <button
              key={k}
              className={tab === k ? "chosen" : ""}
              onClick={() => {
                go(k as Section);
                set("");
              }}
            >
              {label}
            </button>
          ))}
        </div>
        <label className="flex items-center px-6 gap-3 py-3 bg-slate-50">
          <Search size={18} />
          <input
            className="!bg-transparent !border-none !mt-0 !p-1"
            placeholder="Поиск по идентификатору, статусу или содержимому"
            value={search}
            onChange={(e) => set(e.target.value)}
          />
        </label>
        {!rows.length && (
          <Empty
            icon={<Inbox />}
            title="Нет записей"
            sub="Новые данные появятся автоматически."
          />
        )}
        {rows.map((r) => (
          <button
            key={String(r.id || r.event_id)}
            className="line"
            onClick={() => show(String(r.id || r.event_id))}
          >
            <span className="growcell">
              <b>{title(tab, r)}</b>
              <small>
                {stamp(
                  String(
                    r.created_at ||
                      r.started_at ||
                      r.detected_at ||
                      r.received_at,
                  ),
                )}{" "}
                {note(tab, r)}
              </small>
            </span>
            <Badge
              status={String(r.status || r.resolution || r.result || "pending")}
            />
            {r.amount_cents || r.recovered_cents ? (
              <b>{money(Number(r.amount_cents || r.recovered_cents))}</b>
            ) : null}
            <ChevronRight />
          </button>
        ))}
      </section>
      {item && (
        <Modal title={sets[tab] + " · #" + short(id)} close={() => show("")}>
          {tab === "jobs" &&
            item.command_status === "manual_review" &&
            item.status === "failed" && (
              <>
                <p className="mb-3">
                  Перед повтором убедитесь, что списания по заказу не было.
                  Команда сохранит своё место в очереди.
                </p>
                <Notice error={retry.error} />
                <button
                  className="btn mb-4"
                  disabled={retry.isPending}
                  onClick={() => retry.mutate()}
                >
                  Повторить задание
                </button>
              </>
            )}
          {tab === "payments" && (
            <div className="facts">
              <div>
                Пользователь<b className="break-all">{String(item.email)}</b>
              </div>
              <div>
                Сумма<b>{money(Number(item.amount_cents))}</b>
              </div>
              <div>
                Комиссия<b>{money(Number(item.fee_cents))}</b>
              </div>
              <div>
                Источник зачисления
                <b>
                  {item.credit_source === "webhook"
                    ? "Вебхук"
                    : item.credit_source === "reconciliation"
                      ? "Сверка"
                      : "—"}
                </b>
              </div>
              <div>
                Оплата у оператора
                <b>{stamp(String(item.provider_paid_at || ""))}</b>
              </div>
              <div>
                Зачисление<b>{stamp(String(item.credited_at || ""))}</b>
              </div>
              {Boolean(item.credited_at && item.provider_paid_at) && (
                <div>
                  Задержка
                  <b>
                    {Date.parse(String(item.credited_at)) -
                      Date.parse(String(item.provider_paid_at))}{" "}
                    мс
                  </b>
                </div>
              )}
            </div>
          )}
          <pre>{JSON.stringify(item, null, 2)}</pre>
          {!!related.length && (
            <>
              <h3 className="my-3">Связанные записи</h3>
              <pre>{JSON.stringify(related, null, 2)}</pre>
            </>
          )}
        </Modal>
      )}
    </>
  );
}
