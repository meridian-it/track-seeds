"use client";

import { ArrowLeft, Printer } from "lucide-react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense, useEffect, useState } from "react";
import { useApp } from "@/components/app-shell";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { Table, TableBody, TableCell, TableFooter, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { api } from "@/lib/api";
import { dayMonth, monthName, rub } from "@/lib/format";
import type { BillingView, Statement } from "@/lib/types";
import { cn } from "@/lib/utils";

export default function StatementPage() {
  return (
    <Suspense fallback={<Skeleton className="m-6 h-96 rounded-xl" />}>
      <StatementSheet />
    </Suspense>
  );
}

interface Line {
  date: string;
  text: string;
  charged: number;
  paid: number;
  balance: number;
}

/** Операции по порядку: начисление — 1-го числа месяца, оплата — в день, когда пришли деньги; остаток — долг. */
function ledger(s: Statement): Line[] {
  const items = [
    ...s.months.filter((m) => m.charged > 0).map((m) => ({ date: `${m.month}-01`, order: 0, text: `Начислено за ${monthName(m.month)}`, charged: m.charged, paid: 0 })),
    ...s.payments.map((p) => ({ date: p.date, order: 1, text: p.note ? `Оплата · ${p.note}` : "Оплата", charged: 0, paid: p.amount })),
  ].sort((a, b) => a.date.localeCompare(b.date) || a.order - b.order);
  let balance = 0;
  return items.map((i) => {
    balance += i.charged - i.paid;
    return { date: i.date, text: i.text, charged: i.charged, paid: i.paid, balance };
  });
}

function short(day: string): string {
  const [y, m, d] = day.split("-");
  return `${d}.${m}.${y}`;
}

/** Выписка для печати и PDF: одна страница, крупно, только суть. */
function StatementSheet() {
  const { isAdmin } = useApp();
  const userId = useSearchParams().get("user");
  const [view, setView] = useState<BillingView | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api
      .get<BillingView>(isAdmin ? `/admin/billing/${userId}` : "/billing")
      .then(setView)
      .catch((e) => setError(e instanceof Error ? e.message : String(e)));
  }, [isAdmin, userId]);

  if (error) return <p className="p-6 text-sm text-destructive">{error}</p>;
  if (!view) return <Skeleton className="m-6 h-96 rounded-xl" />;
  const s = view.statement;
  if (!s) return <p className="p-6 text-sm text-muted-foreground">Оплата не настроена.</p>;
  const lines = ledger(s);
  const back = isAdmin ? `/billing/?user=${view.user.id}` : "/billing/";

  return (
    <div className="mx-auto flex max-w-3xl flex-col gap-6 p-6 text-base print:max-w-none print:p-0 print:text-[13pt]">
      <style>{"@page { size: A4; margin: 16mm 14mm; }"}</style>
      <div className="flex gap-2 print:hidden">
        <Button onClick={() => window.print()}>
          <Printer /> Печать или PDF
        </Button>
        <Button variant="ghost" render={<Link href={back} />}>
          <ArrowLeft /> Назад
        </Button>
      </div>

      <header className="flex flex-col gap-1">
        <h1 className="text-3xl font-semibold tracking-tight">Выписка по оплате</h1>
        <div className="text-lg">{view.user.name}</div>
        <div className="text-muted-foreground">
          Мониторинг мельниц · {rub(s.price)} в месяц · на {dayMonth(s.today, true)}
        </div>
      </header>

      <div className={cn("rounded-xl border p-4 print:rounded-none", s.overdue ? "border-red-600" : "")}>
        {s.due > 0 ? (
          <>
            <div className="text-muted-foreground">К оплате</div>
            <div className={cn("text-4xl font-semibold tabular-nums", s.overdue && "text-red-600")}>{rub(s.due)}</div>
            <div className="mt-1">
              {s.overdue ? `из них просрочено ${rub(s.overdue)}` : s.due_date ? `до ${dayMonth(s.due_date, true)}` : ""}
            </div>
          </>
        ) : (
          <>
            <div className="text-muted-foreground">Задолженности нет</div>
            <div className="text-2xl font-semibold">
              {s.next.amount > 0 ? `Следующий платёж — ${rub(s.next.amount)} до ${dayMonth(s.next.due, true)}` : "Всё оплачено"}
            </div>
            {s.credit > 0 && <div className="mt-1">Переплата {rub(s.credit)} пойдёт в счёт следующих месяцев</div>}
          </>
        )}
      </div>

      {lines.length > 0 && (
        <Table className="text-base print:text-[12pt]">
          <TableHeader>
            <TableRow>
              <TableHead>Дата</TableHead>
              <TableHead>Операция</TableHead>
              <TableHead className="text-right">Начислено</TableHead>
              <TableHead className="text-right">Оплачено</TableHead>
              <TableHead className="text-right">Долг</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {lines.map((l, i) => (
              <TableRow key={i}>
                <TableCell className="tabular-nums">{short(l.date)}</TableCell>
                <TableCell className="whitespace-normal">{l.text}</TableCell>
                <TableCell className="text-right tabular-nums">{l.charged ? rub(l.charged) : ""}</TableCell>
                <TableCell className="text-right tabular-nums">{l.paid ? rub(l.paid) : ""}</TableCell>
                <TableCell className="text-right tabular-nums">{l.balance > 0 ? rub(l.balance) : l.balance < 0 ? `переплата ${rub(-l.balance)}` : "0 ₽"}</TableCell>
              </TableRow>
            ))}
          </TableBody>
          <TableFooter>
            <TableRow>
              <TableCell colSpan={2} className="font-semibold">
                Итого
              </TableCell>
              <TableCell className="text-right font-semibold tabular-nums">{rub(s.charged)}</TableCell>
              <TableCell className="text-right font-semibold tabular-nums">{rub(s.paid)}</TableCell>
              <TableCell className="text-right font-semibold tabular-nums">{rub(s.due)}</TableCell>
            </TableRow>
          </TableFooter>
        </Table>
      )}

      {s.details && (
        <div>
          <div className="font-semibold">Как оплатить</div>
          <div className="whitespace-pre-line">{s.details}</div>
        </div>
      )}
    </div>
  );
}
