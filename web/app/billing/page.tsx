"use client";

import { CircleCheck, FileText, Plus, Settings2, Trash2, Wallet } from "lucide-react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense, useEffect, useState } from "react";
import { useApp } from "@/components/app-shell";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Empty, EmptyContent, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from "@/components/ui/empty";
import { Field, FieldDescription, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { NativeSelect, NativeSelectOption } from "@/components/ui/native-select";
import { Skeleton } from "@/components/ui/skeleton";
import { Spinner } from "@/components/ui/spinner";
import { Switch } from "@/components/ui/switch";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Textarea } from "@/components/ui/textarea";
import { api, ApiError } from "@/lib/api";
import { dayMonth, monthName, rub, TONE_SOFT, type Tone } from "@/lib/format";
import type { BillingMonth, BillingView, MonthStatus, Statement } from "@/lib/types";
import { useAction } from "@/lib/use-action";
import { cn } from "@/lib/utils";

export default function BillingPage() {
  return (
    <Suspense fallback={<Skeleton className="h-96 rounded-xl" />}>
      <Billing />
    </Suspense>
  );
}

const STATUS: Record<MonthStatus, { text: (m: BillingMonth) => string; tone: Tone }> = {
  paid: { text: () => "Оплачено", tone: "green" },
  due: { text: (m) => `до ${dayMonth(m.due)}`, tone: "amber" },
  overdue: { text: () => "Просрочено", tone: "red" },
  free: { text: () => "Без оплаты", tone: "gray" },
};

/** Клиент видит свою оплату; разработчик — оплату клиента ?user=… и может её вести. */
function Billing() {
  const { isAdmin } = useApp();
  const userId = useSearchParams().get("user");
  const path = isAdmin ? (userId ? `/admin/billing/${userId}` : null) : "/billing";
  const [view, setView] = useState<BillingView | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [terms, setTerms] = useState(false);
  const [paying, setPaying] = useState(false);

  useEffect(() => {
    if (!path) return;
    api
      .get<BillingView>(path)
      .then(setView)
      .catch((e) => setError(e instanceof ApiError && e.status === 404 ? "none" : e instanceof Error ? e.message : String(e)));
  }, [path]);

  if (isAdmin && !userId)
    return (
      <Empty>
        <EmptyHeader>
          <EmptyTitle>Чья оплата?</EmptyTitle>
          <EmptyDescription>Откройте клиента в разделе «Клиенты» → «Оплата».</EmptyDescription>
        </EmptyHeader>
        <EmptyContent>
          <Button render={<Link href="/access" />}>К клиентам</Button>
        </EmptyContent>
      </Empty>
    );
  if (error === "none")
    return (
      <Empty>
        <EmptyHeader>
          <EmptyMedia variant="icon">
            <Wallet />
          </EmptyMedia>
          <EmptyTitle>Оплата не подключена</EmptyTitle>
        </EmptyHeader>
      </Empty>
    );
  if (error) return <p className="text-sm text-destructive">{error}</p>;
  if (!view) return <Skeleton className="h-96 rounded-xl" />;

  const s = view.statement;
  const statementHref = `/billing/statement/${isAdmin ? `?user=${view.user.id}` : ""}`;
  return (
    <div className="mx-auto flex w-full max-w-3xl flex-col gap-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">Оплата</h1>
          {isAdmin && (
            <p className="text-sm text-muted-foreground">
              {view.user.name} · {view.user.username}
              {s && !s.enabled && " · клиенту не показывается"}
            </p>
          )}
        </div>
        <div className="flex flex-wrap gap-2">
          {s && (
            <Button variant="outline" render={<Link href={statementHref} target="_blank" />}>
              <FileText /> Выписка
            </Button>
          )}
          {isAdmin && (
            <>
              <Button variant="outline" onClick={() => setTerms(true)}>
                <Settings2 /> Условия
              </Button>
              {s && (
                <Button onClick={() => setPaying(true)}>
                  <Plus /> Отметить оплату
                </Button>
              )}
            </>
          )}
        </div>
      </div>

      {!s ? (
        <Empty className="border">
          <EmptyHeader>
            <EmptyTitle>Оплата не настроена</EmptyTitle>
            <EmptyDescription>Задайте цену в месяц — клиент увидит, сколько и до какого числа платить.</EmptyDescription>
          </EmptyHeader>
          <EmptyContent>
            <Button onClick={() => setTerms(true)}>Задать цену</Button>
          </EmptyContent>
        </Empty>
      ) : (
        <>
          <Summary s={s} />
          <Months s={s} />
          <Payments s={s} userId={isAdmin ? view.user.id : null} onChanged={setView} />
        </>
      )}

      {isAdmin && (
        <>
          <TermsDialog open={terms} onClose={() => setTerms(false)} view={view} onSaved={setView} />
          {s && <PaymentDialog open={paying} onClose={() => setPaying(false)} view={view} onSaved={setView} />}
        </>
      )}
    </div>
  );
}

/** Главное — сколько и до какого числа платить (или что всё оплачено) и как оплатить. */
function Summary({ s }: { s: Statement }) {
  const owes = s.due > 0;
  return (
    <Card>
      <CardContent className="flex flex-col gap-4">
        {owes ? (
          <div>
            <div className="text-sm text-muted-foreground">К оплате</div>
            <div className={cn("text-4xl font-semibold tracking-tight tabular-nums", s.overdue && "text-red-600")}>{rub(s.due)}</div>
            <div className="mt-1 text-base">
              {s.overdue ? (
                <span className="font-medium text-red-600">просрочено {rub(s.overdue)} — срок был {s.due_date && dayMonth(s.due_date)}</span>
              ) : (
                s.due_date && <>до {dayMonth(s.due_date, true)}</>
              )}
            </div>
          </div>
        ) : (
          <div>
            <div className="flex items-center gap-2 text-sm text-emerald-700 dark:text-emerald-400">
              <CircleCheck className="size-4" /> Всё оплачено
            </div>
            <div className="text-3xl font-semibold tracking-tight">
              {s.paid_until ? `до конца ${monthName(s.paid_until).replace(/^(\S+)/, (w) => genitive(w))}` : "долга нет"}
            </div>
            {s.next.amount > 0 && (
              <div className="mt-1 text-base text-muted-foreground">
                Следующий платёж — {rub(s.next.amount)} до {dayMonth(s.next.due, true)}
                {s.credit > 0 && ` · переплата ${rub(s.credit)} пойдёт в счёт следующих месяцев`}
              </div>
            )}
          </div>
        )}
        <div className="text-sm text-muted-foreground">
          {rub(s.price)} в месяц · платить до {s.due_day} числа
        </div>
        {s.details && (
          <div className="rounded-lg bg-muted p-3">
            <div className="mb-1 text-sm font-medium">Как оплатить</div>
            <div className="whitespace-pre-line text-base">{s.details}</div>
          </div>
        )}
      </CardContent>
    </Card>
  );
}

const GENITIVE: Record<string, string> = {
  январь: "января", февраль: "февраля", март: "марта", апрель: "апреля", май: "мая", июнь: "июня",
  июль: "июля", август: "августа", сентябрь: "сентября", октябрь: "октября", ноябрь: "ноября", декабрь: "декабря",
};
const genitive = (word: string) => GENITIVE[word] ?? word;

function Months({ s }: { s: Statement }) {
  return (
    <Card className="gap-2 pb-2">
      <CardHeader>
        <CardTitle>По месяцам</CardTitle>
      </CardHeader>
      {s.months.length === 0 ? (
        <CardContent className="pb-4 text-sm text-muted-foreground">Первый месяц — {monthName(s.start)}.</CardContent>
      ) : (
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead className="pl-4 sm:pl-6">Месяц</TableHead>
              <TableHead className="hidden text-right sm:table-cell">Начислено</TableHead>
              <TableHead className="hidden text-right sm:table-cell">Оплачено</TableHead>
              <TableHead className="pr-4 text-right sm:pr-6">Статус</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {s.months.map((m) => {
              const st = STATUS[m.status];
              const left = m.charged - m.paid;
              return (
                <TableRow key={m.month}>
                  <TableCell className="pl-4 sm:pl-6">
                    <div className="font-medium">{monthName(m.month, true)}</div>
                    {/* на телефоне суммы — под месяцем, чтобы статус помещался */}
                    <div className="text-xs text-muted-foreground tabular-nums sm:hidden">
                      {rub(m.charged)}
                      {m.paid > 0 && m.paid < m.charged && ` · оплачено ${rub(m.paid)}`}
                    </div>
                  </TableCell>
                  <TableCell className="hidden text-right tabular-nums sm:table-cell">{rub(m.charged)}</TableCell>
                  <TableCell className="hidden text-right tabular-nums sm:table-cell">{m.paid ? rub(m.paid) : "—"}</TableCell>
                  <TableCell className="pr-4 text-right sm:pr-6">
                    <Badge variant="outline" className={cn("ring-1 ring-inset border-transparent", TONE_SOFT[st.tone])}>
                      {m.paid > 0 && left > 0 ? (
                        `${m.status === "overdue" ? "Просрочено" : "Осталось"} ${rub(left)}`
                      ) : m.status === "due" ? (
                        <>
                          <span className="hidden sm:inline">Оплатить</span> до {dayMonth(m.due)}
                        </>
                      ) : (
                        st.text(m)
                      )}
                    </Badge>
                  </TableCell>
                </TableRow>
              );
            })}
          </TableBody>
        </Table>
      )}
    </Card>
  );
}

function Payments({ s, userId, onChanged }: { s: Statement; userId: number | null; onChanged: (v: BillingView) => void }) {
  const { busy, run } = useAction();
  const [removing, setRemoving] = useState<number | null>(null);
  const remove = (id: number) =>
    run("del", async () => onChanged(await api.del<BillingView>(`/admin/billing/${userId}/payments/${id}`)), "Оплата удалена");
  return (
    <Card className="gap-2 pb-2">
      <CardHeader>
        <CardTitle>Платежи</CardTitle>
      </CardHeader>
      {s.payments.length === 0 ? (
        <CardContent className="pb-4 text-sm text-muted-foreground">Пока ни одного.</CardContent>
      ) : (
        <ul className="divide-y">
          {s.payments.map((p) => (
            <li key={p.id} className="flex items-center gap-3 px-6 py-2.5">
              <div className="min-w-0 flex-1">
                <div className="font-medium tabular-nums">{rub(p.amount)}</div>
                <div className="truncate text-sm text-muted-foreground">
                  {dayMonth(p.date, true)}
                  {p.note && ` · ${p.note}`}
                </div>
              </div>
              {userId !== null && (
                <Button variant="ghost" size="icon" aria-label="Удалить оплату" disabled={busy !== null} onClick={() => setRemoving(p.id)}>
                  <Trash2 />
                </Button>
              )}
            </li>
          ))}
        </ul>
      )}
      <AlertDialog open={removing !== null} onOpenChange={(o) => !o && setRemoving(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Удалить оплату?</AlertDialogTitle>
            <AlertDialogDescription>Если её отметили по ошибке. Долг пересчитается.</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Отмена</AlertDialogCancel>
            <AlertDialogAction variant="destructive" onClick={() => removing !== null && remove(removing)}>
              Удалить
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </Card>
  );
}

function currentMonth(): string {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
}

/** Месяцы для выбора: год назад — год вперёд (и уже выбранный, если он вне этого окна). */
function monthOptions(...keep: string[]): string[] {
  const d = new Date();
  const list: string[] = [];
  for (let i = -12; i <= 12; i++) {
    const m = new Date(d.getFullYear(), d.getMonth() + i, 1);
    list.push(`${m.getFullYear()}-${String(m.getMonth() + 1).padStart(2, "0")}`);
  }
  return [...new Set([...list, ...keep.filter(Boolean)])].sort();
}

function TermsDialog({ open, onClose, view, onSaved }: { open: boolean; onClose: () => void; view: BillingView; onSaved: (v: BillingView) => void }) {
  const s = view.statement;
  const { busy, run } = useAction();
  const [price, setPrice] = useState("");
  const [priceFrom, setPriceFrom] = useState(currentMonth());
  const [start, setStart] = useState(currentMonth());
  const [dueDay, setDueDay] = useState("10");
  const [details, setDetails] = useState("");
  const [enabled, setEnabled] = useState(true);

  useEffect(() => {
    if (!open) return;
    setPrice(s ? String(s.price) : "5000");
    setPriceFrom(currentMonth());
    setStart(s?.start ?? currentMonth());
    setDueDay(String(s?.due_day ?? 10));
    setDetails(s?.details ?? "");
    setEnabled(s?.enabled ?? true);
  }, [open, s]);

  const priceChanged = !s || Number(price) !== s.price;
  const save = () =>
    run("save", async () => {
      const body = {
        start,
        due_day: Number(dueDay),
        details,
        enabled,
        ...(priceChanged ? { price: Number(price), price_from: s ? priceFrom : start } : {}),
      };
      onSaved(await api.put<BillingView>(`/admin/billing/${view.user.id}`, body));
      onClose();
    }, "Сохранено");

  return (
    <Dialog open={open} onOpenChange={(o) => !o && onClose()}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>Условия оплаты</DialogTitle>
          <DialogDescription>{view.user.name}: каждый месяц начисляется цена месяца, оплату отмечаете вы.</DialogDescription>
        </DialogHeader>
        <div className="grid grid-cols-2 gap-3">
          <Field className={cn(!(s && priceChanged) && "col-span-2")}>
            <FieldLabel>Цена в месяц, ₽</FieldLabel>
            <Input type="number" inputMode="decimal" min={0} step="any" value={price} onChange={(e) => setPrice(e.target.value)} />
          </Field>
          {s && priceChanged && (
            <Field>
              <FieldLabel>Новая цена — с</FieldLabel>
              <MonthSelect value={priceFrom} onChange={setPriceFrom} options={monthOptions(priceFrom)} />
            </Field>
          )}
          <Field>
            <FieldLabel>Первый месяц</FieldLabel>
            <MonthSelect value={start} onChange={setStart} options={monthOptions(start)} />
          </Field>
          <Field>
            <FieldLabel>Платить до, число</FieldLabel>
            <Input type="number" inputMode="numeric" min={1} max={28} value={dueDay} onChange={(e) => setDueDay(e.target.value)} />
          </Field>
        </div>
        {s && priceChanged && <FieldDescription>Месяцы до {monthName(priceFrom)} останутся по {rub(s.price)}.</FieldDescription>}
        <Field>
          <FieldLabel>Как оплатить</FieldLabel>
          <Textarea rows={3} maxLength={2000} placeholder="Перевод по номеру +7 …, получатель …" value={details} onChange={(e) => setDetails(e.target.value)} />
        </Field>
        <label className="flex items-center justify-between gap-3 text-sm">
          Показывать клиенту
          <Switch checked={enabled} onCheckedChange={setEnabled} />
        </label>
        <DialogFooter>
          <Button disabled={busy !== null || price === "" || dueDay === ""} onClick={save}>
            {busy ? <Spinner /> : null} Сохранить
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function MonthSelect({ value, onChange, options }: { value: string; onChange: (v: string) => void; options: string[] }) {
  return (
    <NativeSelect className="w-full" value={value} onChange={(e) => onChange(e.target.value)}>
      {options.map((m) => (
        <NativeSelectOption key={m} value={m}>
          {monthName(m, true)}
        </NativeSelectOption>
      ))}
    </NativeSelect>
  );
}

function today(): string {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

function PaymentDialog({ open, onClose, view, onSaved }: { open: boolean; onClose: () => void; view: BillingView; onSaved: (v: BillingView) => void }) {
  const s = view.statement!;
  const { busy, run } = useAction();
  const [amount, setAmount] = useState("");
  const [date, setDate] = useState(today());
  const [note, setNote] = useState("");

  useEffect(() => {
    if (!open) return;
    setAmount(String(s.due > 0 ? s.due : s.price));
    setDate(today());
    setNote("");
  }, [open, s]);

  const save = () =>
    run("pay", async () => {
      onSaved(await api.post<BillingView>(`/admin/billing/${view.user.id}/payments`, { date, amount: Number(amount), note }));
      onClose();
    }, "Оплата отмечена");

  return (
    <Dialog open={open} onOpenChange={(o) => !o && onClose()}>
      <DialogContent className="sm:max-w-sm">
        <DialogHeader>
          <DialogTitle>Отметить оплату</DialogTitle>
          <DialogDescription>{s.due > 0 ? `Сейчас долг ${rub(s.due)}.` : "Долга нет — оплата пойдёт в счёт следующих месяцев."}</DialogDescription>
        </DialogHeader>
        <Field>
          <FieldLabel>Сумма, ₽</FieldLabel>
          <Input autoFocus type="number" inputMode="decimal" min={0} step="any" value={amount} onChange={(e) => setAmount(e.target.value)} />
        </Field>
        <Field>
          <FieldLabel>Когда пришли деньги</FieldLabel>
          <Input type="date" max={today()} value={date} onChange={(e) => setDate(e.target.value)} />
        </Field>
        <Field>
          <FieldLabel>Комментарий</FieldLabel>
          <Input maxLength={200} placeholder="перевод, наличные, счёт № …" value={note} onChange={(e) => setNote(e.target.value)} />
        </Field>
        <DialogFooter>
          <Button disabled={busy !== null || !(Number(amount) > 0) || !date} onClick={save}>
            {busy ? <Spinner /> : null} Сохранить
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
