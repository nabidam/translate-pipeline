#!/usr/bin/env python3
"""Create a read-only HTML review workbench for random non-approved sources.

The source text is read from the pipeline's per-document chunk cache while
approval metadata comes from PostgreSQL.  The command never changes database
rows.  Review notes and provisional dispositions are kept in the generated
HTML's browser local storage and can be exported as JSON from the page.

Examples:

    uv run python scripts/review_non_approved_sources.py --count 20
    uv run python scripts/review_non_approved_sources.py -n 10 \
        --html reports/source-review.html --seed 42

``approved IS NOT TRUE`` deliberately includes both unreviewed (NULL) and
rejected (FALSE) chunks, matching the pipeline's meaning of non-approved.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
from collections import Counter
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from typing import Any, Sequence


# Running ``python scripts/<name>.py`` puts ``scripts/`` on sys.path, not the
# project root.  Resolve imports from the checkout so this remains a one-file
# CLI entry point instead of requiring PYTHONPATH setup.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv  # noqa: E402
from sqlalchemy import func  # noqa: E402

from chunk_cache import cache_path, load_chunk_texts  # noqa: E402
from db_manager import DBManager  # noqa: E402
from models import Chunk, Document  # noqa: E402


HTML_TEMPLATE = r'''<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="light dark">
  <title>Source review · __REPORT_DATE__</title>
  <style>
    :root {
      color-scheme: light;
      --ink: #172033;
      --ink-muted: #526079;
      --surface: #ffffff;
      --surface-soft: #f5f7fb;
      --canvas: #eef2f7;
      --line: #d7deea;
      --line-strong: #bcc8d9;
      --brand: #23436d;
      --brand-strong: #102f55;
      --accent: #bf7612;
      --accent-soft: #fff3dc;
      --positive: #176b4d;
      --positive-soft: #e6f5ed;
      --negative: #a62d3a;
      --negative-soft: #fdecef;
      --focus: #2167b1;
      --radius-sm: 8px;
      --radius-md: 14px;
      --radius-lg: 22px;
      --shadow: 0 10px 28px rgba(34, 53, 81, .08);
    }

    [data-theme="dark"] {
      color-scheme: dark;
      --ink: #f1f5fb;
      --ink-muted: #afbdd1;
      --surface: #182231;
      --surface-soft: #202d3e;
      --canvas: #0e1724;
      --line: #34465c;
      --line-strong: #53677f;
      --brand: #9dc4ef;
      --brand-strong: #c5ddf8;
      --accent: #f2bd65;
      --accent-soft: #473822;
      --positive: #78d3a8;
      --positive-soft: #163c31;
      --negative: #ff9ca7;
      --negative-soft: #48252e;
      --focus: #8bc1ff;
      --shadow: 0 12px 32px rgba(0, 0, 0, .22);
    }

    * { box-sizing: border-box; }
    html { scroll-behavior: smooth; }
    body {
      margin: 0;
      background: var(--canvas);
      color: var(--ink);
      font: 16px/1.55 Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }
    button, input, select, textarea { font: inherit; }
    button, select, input[type="radio"] { cursor: pointer; }
    button, select, input, textarea { color: inherit; }
    :focus-visible { outline: 3px solid var(--focus); outline-offset: 3px; }
    .skip-link {
      position: fixed; left: 16px; top: 12px; z-index: 10;
      transform: translateY(-160%); padding: 10px 14px;
      background: var(--surface); color: var(--brand-strong); border: 2px solid var(--focus);
      border-radius: var(--radius-sm); font-weight: 700;
    }
    .skip-link:focus { transform: translateY(0); }
    .shell { max-width: 1440px; margin: 0 auto; padding: 24px clamp(16px, 4vw, 56px) 64px; }
    .topbar { display: flex; justify-content: space-between; gap: 24px; align-items: flex-start; margin-bottom: 32px; }
    .brand { display: flex; gap: 14px; align-items: center; }
    .brand-mark {
      display: grid; place-items: center; width: 48px; height: 48px;
      background: var(--brand); color: var(--surface); border-radius: 12px;
      font-family: Georgia, serif; font-weight: 700; letter-spacing: -.08em;
    }
    h1, h2, h3, .stat-value { font-family: Georgia, "Times New Roman", serif; }
    h1 { margin: 0; font-size: clamp(1.65rem, 3vw, 2.45rem); line-height: 1.05; letter-spacing: -.025em; }
    .eyebrow { margin: 0 0 3px; color: var(--accent); text-transform: uppercase; letter-spacing: .12em; font-size: .72rem; font-weight: 800; }
    .subtitle { margin: 7px 0 0; color: var(--ink-muted); max-width: 62ch; }
    .top-actions { display: flex; gap: 8px; flex-wrap: wrap; justify-content: flex-end; }
    .button, .select, .search-input {
      min-height: 44px; border: 1px solid var(--line-strong); border-radius: var(--radius-sm);
      background: var(--surface); padding: 9px 13px; transition: background-color 180ms ease, border-color 180ms ease, transform 180ms ease;
    }
    .button { font-weight: 700; }
    .button:hover { border-color: var(--brand); background: var(--surface-soft); }
    .button:active { transform: scale(.98); }
    .button.primary { background: var(--brand); border-color: var(--brand); color: var(--surface); }
    .button.primary:hover { background: var(--brand-strong); border-color: var(--brand-strong); }
    .button.compact { min-height: 40px; padding: 7px 11px; font-size: .9rem; }
    .icon { width: 18px; height: 18px; vertical-align: -4px; margin-right: 5px; fill: none; stroke: currentColor; stroke-linecap: round; stroke-linejoin: round; stroke-width: 1.8; }
    .stats { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; margin-bottom: 24px; }
    .stat { background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius-md); padding: 18px; box-shadow: var(--shadow); }
    .stat-label { color: var(--ink-muted); font-size: .78rem; font-weight: 800; letter-spacing: .08em; text-transform: uppercase; }
    .stat-value { display: block; margin-top: 7px; font-size: 2rem; line-height: 1; }
    .stat-note { display: block; margin-top: 7px; color: var(--ink-muted); font-size: .82rem; }
    .workspace { display: grid; grid-template-columns: minmax(220px, .25fr) minmax(0, 1fr); align-items: start; gap: 18px; }
    .panel { background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius-md); box-shadow: var(--shadow); }
    .controls { position: sticky; top: 16px; padding: 18px; }
    .controls h2 { margin: 0 0 14px; font-size: 1.25rem; }
    .field { display: grid; gap: 7px; margin-bottom: 14px; }
    .field label { font-size: .84rem; font-weight: 750; }
    .search-input, .select { width: 100%; }
    .helper { margin: -4px 0 0; color: var(--ink-muted); font-size: .8rem; }
    .control-divider { height: 1px; background: var(--line); margin: 18px 0; }
    .status-legend { display: grid; gap: 9px; color: var(--ink-muted); font-size: .84rem; }
    .legend-item { display: flex; gap: 8px; align-items: center; }
    .dot { width: 9px; height: 9px; border-radius: 50%; background: var(--line-strong); flex: 0 0 auto; }
    .dot.pending { background: var(--accent); }
    .dot.rejected { background: var(--negative); }
    .dot.reviewed { background: var(--positive); }
    .results { min-width: 0; }
    .results-head { display: flex; justify-content: space-between; gap: 16px; align-items: baseline; margin: 0 0 12px; }
    .results-head h2 { margin: 0; font-size: 1.5rem; }
    .result-count { color: var(--ink-muted); font-size: .9rem; }
    .report-note { margin: 0 0 12px; padding: 11px 13px; border-left: 4px solid var(--accent); background: var(--accent-soft); color: var(--ink); border-radius: var(--radius-sm); font-size: .88rem; }
    .review-list { display: grid; gap: 14px; }
    .review-card { background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius-lg); overflow: hidden; box-shadow: var(--shadow); }
    .card-head { display: flex; justify-content: space-between; gap: 16px; padding: 18px 20px; border-bottom: 1px solid var(--line); }
    .card-title { min-width: 0; }
    .card-kicker { color: var(--accent); font-size: .76rem; font-weight: 800; letter-spacing: .08em; text-transform: uppercase; }
    .card-title h3 { margin: 5px 0 2px; font-size: 1.24rem; overflow-wrap: anywhere; }
    .card-meta { margin: 0; color: var(--ink-muted); font-size: .86rem; overflow-wrap: anywhere; }
    .badges { display: flex; gap: 7px; flex-wrap: wrap; justify-content: flex-end; align-content: flex-start; }
    .badge { display: inline-flex; align-items: center; min-height: 28px; border-radius: 999px; padding: 3px 9px; background: var(--surface-soft); border: 1px solid var(--line); color: var(--ink-muted); font-size: .75rem; font-weight: 800; white-space: nowrap; }
    .badge.pending { color: var(--accent); background: var(--accent-soft); border-color: transparent; }
    .badge.rejected { color: var(--negative); background: var(--negative-soft); border-color: transparent; }
    .card-body { padding: 20px; }
    .source-label { display: flex; justify-content: space-between; gap: 10px; align-items: center; margin-bottom: 8px; font-size: .78rem; font-weight: 800; letter-spacing: .08em; text-transform: uppercase; }
    .char-count { color: var(--ink-muted); font-weight: 500; letter-spacing: 0; text-transform: none; }
    .source-text { margin: 0 0 18px; padding: 17px; max-height: 420px; overflow: auto; background: var(--surface-soft); border: 1px solid var(--line); border-radius: var(--radius-sm); white-space: pre-wrap; overflow-wrap: anywhere; font: 1rem/1.72 Georgia, "Times New Roman", serif; }
    .analysis-grid { display: grid; grid-template-columns: minmax(0, 1.3fr) minmax(230px, .7fr); gap: 14px; }
    textarea { width: 100%; min-height: 116px; resize: vertical; padding: 11px 12px; background: var(--surface); border: 1px solid var(--line-strong); border-radius: var(--radius-sm); line-height: 1.5; }
    .disposition { display: grid; gap: 8px; }
    .disposition legend { padding: 0; margin-bottom: 4px; font-size: .84rem; font-weight: 800; }
    .choice { display: flex; gap: 8px; align-items: center; min-height: 40px; padding: 7px 9px; border: 1px solid var(--line); border-radius: var(--radius-sm); color: var(--ink-muted); font-size: .88rem; }
    .choice:has(input:checked) { border-color: var(--brand); color: var(--ink); background: var(--surface-soft); }
    .choice input { width: 18px; height: 18px; accent-color: var(--brand); }
    .card-footer { display: flex; justify-content: space-between; gap: 12px; align-items: center; padding: 12px 20px; background: var(--surface-soft); border-top: 1px solid var(--line); }
    .save-state { color: var(--ink-muted); font-size: .8rem; }
    .empty { padding: 44px 24px; text-align: center; }
    .empty h3 { margin: 0 0 6px; font-size: 1.35rem; }
    .empty p { margin: 0 auto; max-width: 48ch; color: var(--ink-muted); }
    footer { margin-top: 30px; color: var(--ink-muted); font-size: .82rem; text-align: center; }
    .toast { position: fixed; right: 18px; bottom: 18px; z-index: 5; max-width: min(360px, calc(100vw - 36px)); padding: 12px 15px; background: var(--brand-strong); color: var(--surface); border-radius: var(--radius-sm); box-shadow: var(--shadow); opacity: 0; transform: translateY(10px); pointer-events: none; transition: opacity 180ms ease, transform 180ms ease; }
    .toast.show { opacity: 1; transform: translateY(0); }
    @media (max-width: 900px) {
      .workspace { grid-template-columns: 1fr; }
      .controls { position: static; }
      .controls-inner { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
      .controls h2, .control-divider, .status-legend { grid-column: 1 / -1; }
      .field { margin: 0; }
    }
    @media (max-width: 640px) {
      .shell { padding: 18px 12px 48px; }
      .topbar, .results-head, .card-head, .card-footer { display: block; }
      .top-actions { justify-content: flex-start; margin-top: 18px; }
      .stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .stat { padding: 14px; }
      .stat-value { font-size: 1.65rem; }
      .controls-inner { grid-template-columns: 1fr; }
      .badges { justify-content: flex-start; margin-top: 12px; }
      .analysis-grid { grid-template-columns: 1fr; }
      .card-footer .button { margin-top: 9px; width: 100%; }
    }
    @media (prefers-reduced-motion: reduce) {
      *, *::before, *::after { scroll-behavior: auto !important; transition-duration: .01ms !important; animation-duration: .01ms !important; }
    }
  </style>
</head>
<body>
  <a class="skip-link" href="#review-results">Skip to review cards</a>
  <div class="shell">
    <header class="topbar">
      <div class="brand">
        <div class="brand-mark" aria-hidden="true">SR</div>
        <div>
          <p class="eyebrow">Translation operations · read-only</p>
          <h1>Source review desk</h1>
          <p class="subtitle">A focused random sample of source texts that are not yet approved. Capture your analysis locally, then export it when the pass is complete.</p>
        </div>
      </div>
      <div class="top-actions">
        <button class="button" id="theme-toggle" type="button" aria-label="Switch color theme">
          <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4"></circle><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41"></path></svg>
          Theme
        </button>
        <button class="button primary" id="export-json" type="button">
          <svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v12M7 10l5 5 5-5M5 21h14"></path></svg>
          Export review JSON
        </button>
      </div>
    </header>

    <section class="stats" aria-label="Review summary">
      <div class="stat"><span class="stat-label">Showing</span><strong class="stat-value" id="stat-showing">0</strong><span class="stat-note">source texts in this report</span></div>
      <div class="stat"><span class="stat-label">Requested</span><strong class="stat-value" id="stat-requested">0</strong><span class="stat-note">random sample size</span></div>
      <div class="stat"><span class="stat-label">Domains</span><strong class="stat-value" id="stat-domains">0</strong><span class="stat-note">represented in sample</span></div>
      <div class="stat"><span class="stat-label">Annotated</span><strong class="stat-value" id="stat-annotated">0</strong><span class="stat-note">notes or dispositions saved</span></div>
    </section>

    <main class="workspace" id="review-results" tabindex="-1">
      <aside class="panel controls" aria-label="Review controls">
        <div class="controls-inner">
          <h2>Find a source</h2>
          <div class="field">
            <label for="search">Search text or document</label>
            <input class="search-input" id="search" type="search" placeholder="Try a phrase, ID, or path">
          </div>
          <div class="field">
            <label for="domain-filter">Domain</label>
            <select class="select" id="domain-filter"><option value="">All domains</option></select>
          </div>
          <div class="field">
            <label for="annotation-filter">Annotation</label>
            <select class="select" id="annotation-filter">
              <option value="all">All cards</option>
              <option value="unannotated">Needs review</option>
              <option value="annotated">Annotated</option>
            </select>
          </div>
          <div class="control-divider"></div>
          <div class="status-legend" aria-label="Approval legend">
            <div class="legend-item"><span class="dot pending"></span>Not reviewed by pipeline</div>
            <div class="legend-item"><span class="dot rejected"></span>Rejected by pipeline gate</div>
            <div class="legend-item"><span class="dot reviewed"></span>Your review annotation</div>
          </div>
        </div>
      </aside>

      <section class="results" aria-labelledby="results-heading">
        <div class="results-head">
          <h2 id="results-heading">Review queue</h2>
          <span class="result-count" id="result-count" aria-live="polite">0 matching sources</span>
        </div>
        <div class="report-note" id="report-note" role="status" hidden></div>
        <div class="review-list" id="review-list"></div>
      </section>
    </main>

    <footer>Generated __REPORT_DATE__ · seed __REPORT_SEED__ · report is read-only; browser notes are not written to the database.</footer>
  </div>
  <div class="toast" id="toast" role="status" aria-live="polite"></div>
  <script id="report-payload" type="application/json">__REPORT_PAYLOAD__</script>
  <script>
    (() => {
      const payload = JSON.parse(document.getElementById('report-payload').textContent);
      const storageKey = `source-review:${payload.report_key}`;
      const list = document.getElementById('review-list');
      const search = document.getElementById('search');
      const domainFilter = document.getElementById('domain-filter');
      const annotationFilter = document.getElementById('annotation-filter');
      const toast = document.getElementById('toast');
      let annotations = readAnnotations();
      let toastTimer;

      function readAnnotations() {
        try { return JSON.parse(localStorage.getItem(storageKey) || '{}'); }
        catch (_error) { return {}; }
      }

      function saveAnnotations() {
        try { localStorage.setItem(storageKey, JSON.stringify(annotations)); }
        catch (_error) { showToast('Browser storage is unavailable; export before closing this report.'); }
        updateStats();
      }

      function getAnnotation(id) { return annotations[id] || { note: '', disposition: '' }; }

      function isAnnotated(annotation) {
        return Boolean(annotation && (annotation.note.trim() || annotation.disposition));
      }

      function showToast(message) {
        toast.textContent = message;
        toast.classList.add('show');
        clearTimeout(toastTimer);
        toastTimer = setTimeout(() => toast.classList.remove('show'), 2800);
      }

      function setTheme(theme) {
        document.documentElement.dataset.theme = theme;
        try { localStorage.setItem('source-review-theme', theme); } catch (_error) { /* file:// storage may be blocked */ }
      }

      function renderDomainOptions() {
        [...new Set(payload.items.map(item => item.domain))].sort().forEach(domain => {
          const option = document.createElement('option');
          option.value = domain;
          option.textContent = domain;
          domainFilter.appendChild(option);
        });
      }

      function visibleItems() {
        const term = search.value.trim().toLowerCase();
        return payload.items.filter(item => {
          const annotation = getAnnotation(item.id);
          const haystack = `${item.document_path} ${item.id} ${item.domain} ${item.source}`.toLowerCase();
          const matchesTerm = !term || haystack.includes(term);
          const matchesDomain = !domainFilter.value || item.domain === domainFilter.value;
          const matchesAnnotation = annotationFilter.value === 'all'
            || (annotationFilter.value === 'annotated' && isAnnotated(annotation))
            || (annotationFilter.value === 'unannotated' && !isAnnotated(annotation));
          return matchesTerm && matchesDomain && matchesAnnotation;
        });
      }

      function updateStats() {
        const annotatedCount = payload.items.filter(item => isAnnotated(getAnnotation(item.id))).length;
        document.getElementById('stat-showing').textContent = payload.items.length;
        document.getElementById('stat-requested').textContent = payload.requested_count;
        document.getElementById('stat-domains').textContent = new Set(payload.items.map(item => item.domain)).size;
        document.getElementById('stat-annotated').textContent = annotatedCount;
      }

      function updateReportNote() {
        const messages = [];
        if (payload.items.length < payload.requested_count) {
          messages.push(`This report contains ${payload.items.length.toLocaleString()} source-bearing row${payload.items.length === 1 ? '' : 's'} of the ${payload.requested_count.toLocaleString()} requested.`);
        }
        if (payload.missing_cache_count) {
          messages.push(`${payload.missing_cache_count.toLocaleString()} eligible row${payload.missing_cache_count === 1 ? ' was' : 's were'} skipped because cache text was missing or empty.`);
        }
        const note = document.getElementById('report-note');
        note.textContent = messages.join(' ');
        note.hidden = messages.length === 0;
      }

      function cardTemplate(item, index) {
        const annotation = getAnnotation(item.id);
        const approvalClass = item.approved === false ? 'rejected' : 'pending';
        const approvalLabel = item.approved === false ? 'Gate rejected' : 'Not reviewed';
        const status = item.status.replaceAll('_', ' ');
        const safe = value => String(value).replace(/[&<>"']/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
        return `<article class="review-card" data-card-id="${safe(item.id)}">
          <div class="card-head">
            <div class="card-title">
              <div class="card-kicker">Sample ${index + 1} · ${safe(item.domain)}</div>
              <h3>${safe(item.document_path)}</h3>
              <p class="card-meta">Chunk ${safe(item.id)} · ${item.char_count.toLocaleString()} characters · attempt ${safe(item.attempts)}</p>
            </div>
            <div class="badges"><span class="badge ${approvalClass}">${approvalLabel}</span><span class="badge">${safe(status)}</span></div>
          </div>
          <div class="card-body">
            <div class="source-label"><span>Source text</span><span class="char-count">${item.char_count.toLocaleString()} chars</span></div>
            <div class="source-text" tabindex="0">${safe(item.source)}</div>
            <div class="analysis-grid">
              <div class="field">
                <label for="note-${safe(item.id)}">Review notes</label>
                <textarea id="note-${safe(item.id)}" data-note-for="${safe(item.id)}" placeholder="What should an approver check? Note language, structure, noise, or other concerns.">${safe(annotation.note)}</textarea>
              </div>
              <fieldset class="disposition">
                <legend>My provisional read</legend>
                <label class="choice"><input type="radio" name="disposition-${safe(item.id)}" value="likely_approve" data-disposition-for="${safe(item.id)}" ${annotation.disposition === 'likely_approve' ? 'checked' : ''}>Likely approve</label>
                <label class="choice"><input type="radio" name="disposition-${safe(item.id)}" value="needs_attention" data-disposition-for="${safe(item.id)}" ${annotation.disposition === 'needs_attention' ? 'checked' : ''}>Needs attention</label>
                <label class="choice"><input type="radio" name="disposition-${safe(item.id)}" value="likely_reject" data-disposition-for="${safe(item.id)}" ${annotation.disposition === 'likely_reject' ? 'checked' : ''}>Likely reject</label>
              </fieldset>
            </div>
          </div>
          <div class="card-footer"><span class="save-state" data-save-state="${safe(item.id)}">${isAnnotated(annotation) ? 'Saved locally' : 'No annotation yet'}</span><button class="button compact" type="button" data-copy-for="${safe(item.id)}">Copy source text</button></div>
        </article>`;
      }

      function render() {
        const items = visibleItems();
        document.getElementById('result-count').textContent = `${items.length.toLocaleString()} matching source${items.length === 1 ? '' : 's'}`;
        if (!items.length) {
          list.innerHTML = `<div class="panel empty"><h3>No sources match</h3><p>Try clearing the search or filters. Your annotations are still saved locally.</p></div>`;
          return;
        }
        list.innerHTML = items.map((item, index) => cardTemplate(item, index)).join('');
      }

      function persistField(id, field, value) {
        annotations[id] = { ...getAnnotation(id), [field]: value };
        saveAnnotations();
        const state = document.querySelector(`[data-save-state="${CSS.escape(id)}"]`);
        if (state) state.textContent = 'Saved locally';
      }

      document.addEventListener('input', event => {
        if (event.target.matches('[data-note-for]')) persistField(event.target.dataset.noteFor, 'note', event.target.value);
        if (event.target === search) render();
      });
      document.addEventListener('change', event => {
        if (event.target.matches('[data-disposition-for]')) persistField(event.target.dataset.dispositionFor, 'disposition', event.target.value);
        if (event.target === domainFilter || event.target === annotationFilter) render();
      });
      document.addEventListener('click', async event => {
        const button = event.target.closest('[data-copy-for]');
        if (!button) return;
        const item = payload.items.find(candidate => candidate.id === button.dataset.copyFor);
        if (!item) return;
        try {
          await navigator.clipboard.writeText(item.source);
          showToast('Source text copied to clipboard.');
        } catch (_error) {
          showToast('Clipboard access is unavailable in this browser.');
        }
      });
      document.getElementById('export-json').addEventListener('click', () => {
        const exportRows = payload.items.map(item => ({
          id: item.id, document_path: item.document_path, domain: item.domain,
          approved: item.approved, status: item.status, source: item.source,
          note: getAnnotation(item.id).note, disposition: getAnnotation(item.id).disposition,
        }));
        const blob = new Blob([JSON.stringify({ exported_at: new Date().toISOString(), report_key: payload.report_key, items: exportRows }, null, 2)], { type: 'application/json' });
        const link = document.createElement('a');
        link.href = URL.createObjectURL(blob);
        link.download = `source-review-${payload.report_key}.json`;
        link.click();
        URL.revokeObjectURL(link.href);
        showToast('Review JSON downloaded.');
      });
      document.getElementById('theme-toggle').addEventListener('click', () => {
        setTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark');
      });

      let storedTheme = null;
      try { storedTheme = localStorage.getItem('source-review-theme'); } catch (_error) { /* use light theme */ }
      if (storedTheme) setTheme(storedTheme);
      renderDomainOptions();
      updateStats();
      updateReportNote();
      render();
    })();
  </script>
</body>
</html>
'''


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Create a read-only HTML workbench for random non-approved source texts."
    )
    parser.add_argument(
        "-n",
        "--count",
        type=int,
        default=10,
        help="number of source texts to sample (default: 10)",
    )
    parser.add_argument(
        "--output",
        "--html",
        dest="output",
        help="HTML output path (default: source_review_<timestamp>.html)",
    )
    parser.add_argument(
        "--config", default="config.yaml", help="pipeline config path (default: config.yaml)"
    )
    parser.add_argument(
        "--chunks-dir",
        help="source chunk-cache directory (default: translate.chunks_dir from config)",
    )
    parser.add_argument(
        "--db-url",
        help="database URL; defaults to POSTGRES_URL from the environment/.env",
    )
    parser.add_argument(
        "--seed",
        type=int,
        help="optional deterministic seed; without it the database randomizes the sample",
    )
    return parser


def load_chunks_dir(config_path: Path, override: str | None) -> Path:
    if override:
        return Path(override).expanduser()

    try:
        import yaml

        with config_path.open("r", encoding="utf-8") as config_file:
            config = yaml.safe_load(config_file) or {}
    except OSError as error:
        raise ValueError(f"cannot read config {config_path}: {error}") from error
    except Exception as error:
        raise ValueError(f"cannot parse config {config_path}: {error}") from error

    value = config.get("translate", {}).get("chunks_dir", "translate_chunks")
    return Path(value).expanduser()


def _source_for(
    chunks_dir: Path,
    document_id: int,
    chunk_idx: int,
    cache_by_document: dict[int, dict[str, list[str]]],
) -> str | None:
    if document_id not in cache_by_document:
        cache_by_document[document_id] = load_chunk_texts(
            cache_path(str(chunks_dir), document_id)
        )
    chunks = cache_by_document[document_id].get(str(document_id), [])
    if chunk_idx < 0 or chunk_idx >= len(chunks):
        return None
    source = chunks[chunk_idx]
    if not isinstance(source, str) or not source.strip():
        return None
    return source.replace("\x00", "")


def collect_sample(
    db: DBManager, chunks_dir: Path, count: int, seed: int | None
) -> tuple[list[dict[str, Any]], int, int]:
    """Return source-bearing sample items plus eligible/missing-cache counts."""
    with db.get_session() as session:
        base_query = (
            session.query(
                Chunk.id,
                Chunk.document_id,
                Chunk.chunk_idx,
                Chunk.domain,
                Chunk.status,
                Chunk.approved,
                Chunk.attempts,
                Document.rel_path,
            )
            .join(Document, Chunk.document_id == Document.id)
            .filter(Chunk.approved.is_not(True))
        )
        eligible_count = base_query.count()
        if seed is None:
            rows = base_query.order_by(func.random()).all()
        else:
            all_rows = base_query.order_by(Chunk.id).all()
            # Shuffle the full candidate set so missing cache files do not
            # prevent a seeded run from topping up to N when other rows have
            # usable source text.
            random.Random(seed).shuffle(all_rows)
            rows = all_rows

    cache_by_document: dict[int, dict[str, list[str]]] = {}
    items: list[dict[str, Any]] = []
    missing_cache_count = 0
    for row in rows:
        source = _source_for(chunks_dir, row.document_id, row.chunk_idx, cache_by_document)
        if source is None:
            missing_cache_count += 1
            continue
        item_id = f"{row.document_id}:{row.chunk_idx}"
        items.append(
            {
                "id": item_id,
                "document_id": row.document_id,
                "chunk_idx": row.chunk_idx,
                "document_path": row.rel_path,
                "domain": row.domain or "unknown",
                "status": row.status.value if hasattr(row.status, "value") else str(row.status),
                "approved": row.approved,
                "attempts": row.attempts or 0,
                "source": source,
                "char_count": len(source),
            }
        )
        if len(items) >= count:
            break

    return items, eligible_count, missing_cache_count


def _json_for_script(value: Any) -> str:
    """Serialize data safely inside a script element."""
    return (
        json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def write_report(
    output_path: Path,
    items: list[dict[str, Any]],
    requested_count: int,
    seed: int | None,
    eligible_count: int,
    missing_cache_count: int,
) -> None:
    now = datetime.now(timezone.utc)
    report_key = now.strftime("%Y%m%d-%H%M%S")
    domain_counts = Counter(item["domain"] for item in items)
    report_date = now.strftime("%Y-%m-%d %H:%M UTC")
    seed_label = str(seed) if seed is not None else "random"
    payload = {
        "report_key": report_key,
        "requested_count": requested_count,
        "eligible_count": eligible_count,
        "missing_cache_count": missing_cache_count,
        "domain_counts": dict(domain_counts),
        "items": items,
    }
    html = HTML_TEMPLATE.replace("__REPORT_DATE__", escape(report_date))
    html = html.replace("__REPORT_SEED__", escape(seed_label))
    html = html.replace("__REPORT_PAYLOAD__", _json_for_script(payload))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(html, encoding="utf-8")


def _default_output() -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Path(f"source_review_{stamp}.html")


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.count <= 0:
        print("error: --count must be greater than zero", file=sys.stderr)
        return 2

    load_dotenv()
    db_url = args.db_url or os.getenv("POSTGRES_URL")
    if not db_url:
        print("error: set POSTGRES_URL or pass --db-url", file=sys.stderr)
        return 2

    try:
        chunks_dir = load_chunks_dir(Path(args.config), args.chunks_dir)
        items, eligible_count, missing_cache_count = collect_sample(
            DBManager(db_url), chunks_dir, args.count, args.seed
        )
        output_path = Path(args.output) if args.output else _default_output()
        write_report(
            output_path,
            items,
            args.count,
            args.seed,
            eligible_count,
            missing_cache_count,
        )
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    except Exception as error:
        print(f"error: database/sample collection failed: {error}", file=sys.stderr)
        return 1

    print(f"Wrote {output_path} ({len(items):,} source texts)")
    print(f"Eligible non-approved chunks: {eligible_count:,}")
    if len(items) < args.count:
        print(
            f"Warning: requested {args.count:,}, found {len(items):,} source-bearing rows."
        )
    if missing_cache_count:
        print(f"Skipped {missing_cache_count:,} eligible rows with missing/empty cache text.")
    print("Read-only report: database approvals were not changed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
