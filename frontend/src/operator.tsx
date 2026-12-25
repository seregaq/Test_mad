import { useState } from "react";
import { Link, useParams } from "react-router-dom";
import { useMutation, useQuery } from "@tanstack/react-query";
import {
  ChevronRight,
  CreditCard,
  Send,
  ArrowLeft,
  Check,
  ArrowRight,
} from "lucide-react";
import {
  client,
  request,
  stamp,
  short,
  money,
  Badge,
  Empty,
  Notice,
  Loading,
  Spinner,
  Ribbon,
} from "./shared";
type Snapshot = {
  event_id: string;
  provider_payment_id: string;
  merchant_payment_id: string;
  version: number;
  status: string;
  amount_cents: number;
  updated_at: string;
  delivery_status: string;
  refund_status?: string;
  deliveries: Delivery[];
};
type Delivery = {
  id: string;
  event_id: string;
  payment_version: number;
  status: string;
  available_at: string;
  attempt_count: number;
  last_error?: string;
};
const modes: Record<string, string> = {
  normal: "Обычная доставка",
  dropped: "Потерять вебхук",
  delayed: "Задержать вебхук",
  duplicate: "Доставить дважды",
  manual: "Отправить вручную",
};
function refresh() {
  client.invalidateQueries({ queryKey: ["mock"] });
}
function Payment({ id }: { id: string }) {
  const [mode, choose] = useState("normal"),
    [delay, seconds] = useState("30");
  const url = "/mock/payments/" + id;
  const {
    data: p,
    isPending,
    error,
  } = useQuery({
    queryKey: ["mock", id],
    queryFn: () => request<Snapshot>(url),
    refetchInterval: 1500,
  });
  const action = useMutation({
    mutationFn: (status: string) =>
      request(url + "/resolve", {
        status,
        mode,
        delay_seconds: mode === "delayed" ? Number(delay) : 0,
      }),
    onSuccess: refresh,
  });
  const send = useMutation({
    mutationFn: (event: string) =>
      request("/mock/events/" + event + "/resend", {}),
    onSuccess: refresh,
  });
  if (isPending) return <Loading />;
  if (!p) return <Notice error={error} />;
  const cancel = p.status === "cancelled",
    end = ["succeeded", "declined"].includes(p.status);
  return (
    <>
      <Notice error={error} />
      <div className="summary">
        <div className="hero balance">
          <Ribbon />
          <b>Платёж #{short(p.merchant_payment_id)}</b>
          <strong>{money(p.amount_cents)}</strong>
          <div>
            <Badge status={p.status} label={cancel ? "Отменён" : undefined} />
          </div>
        </div>
        <section className="card topup">
          {!end ? (
            <form
              className="grid gap-3"
              onSubmit={(e) => {
                e.preventDefault();
                action.mutate("succeeded");
              }}
            >
              <h2>
                {cancel ? "Позднее подтверждение" : "Подтверждение платежа"}
              </h2>
              {cancel && (
                <p>
                  Платёж отменён. Если подтвердить его сейчас, магазин должен
                  вернуть деньги.
                </p>
              )}
              <label>
                Сценарий вебхука
                <select value={mode} onChange={(e) => choose(e.target.value)}>
                  {Object.entries(modes).map(([v, label]) => (
                    <option key={v} value={v}>
                      {label}
                    </option>
                  ))}
                </select>
              </label>
              {mode === "delayed" && (
                <label>
                  Задержка в секундах
                  <input
                    type="number"
                    min="1"
                    max="86400"
                    required
                    value={delay}
                    onChange={(e) => seconds(e.target.value)}
                  />
                </label>
              )}
              <button
                className="btn"
                disabled={action.isPending || action.isSuccess}
              >
                Подтвердить оплату {action.isPending ? <Spinner /> : <Check />}
              </button>
              {!cancel && (
                <button
                  type="button"
                  className="btn light"
                  disabled={action.isPending || action.isSuccess}
                  onClick={() => action.mutate("declined")}
                >
                  Отклонить
                </button>
              )}
            </form>
          ) : (
            <>
              <h2>
                {p.status === "succeeded"
                  ? "Оплата подтверждена"
                  : "Платёж отклонён"}
              </h2>
              <div className="facts">
                <div>
                  Платёж оператора<b>#{short(id)}</b>
                </div>
                <div>
                  Вебхук <Badge status={p.delivery_status} />
                </div>
                {p.refund_status && (
                  <div>
                    Возврат{" "}
                    <Badge
                      status={p.refund_status}
                      label={
                        p.refund_status === "succeeded" ? "Выполнен" : undefined
                      }
                    />
                  </div>
                )}
              </div>
              <Link className="btn w-full" to="/?tab=payments">
                Вернуться в магазин <ArrowRight />
              </Link>
            </>
          )}
          <Notice error={action.error} />
        </section>
      </div>
      <section className="card history">
        <div className="tabs">
          <h2>Доставка вебхуков</h2>
        </div>
        <Notice error={send.error} />
        {p.deliveries.map((d) => (
          <div key={d.id} className="line">
            <span className="growcell">
              <b>
                Событие #{short(d.event_id)} · v{d.payment_version}
              </b>
              <small>
                {stamp(d.available_at)} · Попыток {d.attempt_count}
              </small>
              {d.last_error && <small>{d.last_error}</small>}
            </span>
            <Badge status={d.status} />
            <button
              className="btn light compact"
              disabled={send.isPending}
              onClick={() => send.mutate(d.event_id)}
            >
              <Send />
              {d.attempt_count ? "Повторить" : "Отправить"}
            </button>
          </div>
        ))}
      </section>
    </>
  );
}
function List() {
  const { data, error, isPending } = useQuery({
    queryKey: ["mock", "list"],
    queryFn: () => request<Snapshot[]>("/mock/payments"),
    refetchInterval: 2000,
  });
  return (
    <section className="card history">
      <div className="tabs">
        <h2>Платежи оператора</h2>
      </div>
      <Notice error={error} />
      {isPending && <Loading />}
      {data?.length === 0 && (
        <Empty
          title="Платежей пока нет"
          sub="Создайте пополнение в магазине."
          icon={<CreditCard />}
        />
      )}
      {data?.map((p) => (
        <Link
          className="line"
          key={p.provider_payment_id}
          to={"/operator/" + p.provider_payment_id}
        >
          <span className="pict">
            <CreditCard />
          </span>
          <span className="growcell">
            <b>Пополнение #{short(p.merchant_payment_id)}</b>
            <small>
              {stamp(p.updated_at)} · v{p.version}
            </small>
          </span>
          <Badge
            status={p.status}
            label={p.status === "cancelled" ? "Отменён" : undefined}
          />
          <b>{money(p.amount_cents)}</b>
          <ChevronRight />
        </Link>
      ))}
    </section>
  );
}
export default function Operator() {
  const { id } = useParams();
  return (
    <>
      <div className="page-title">
        <h1>Тестовый оператор</h1>
        <Link to={id ? "/operator" : "/"} className="textbtn flex gap-2">
          <ArrowLeft size={18} />
          {id ? "Все платежи" : "В магазин"}
        </Link>
      </div>
      {id ? <Payment key={id} id={id} /> : <List />}
    </>
  );
}
