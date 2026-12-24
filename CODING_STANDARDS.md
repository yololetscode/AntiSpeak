---
name: coding-directive
description: >-
  Core coding quality, readability, security, and frontend maintainability directive.
  Use at the start of every project and consult whenever coding, refactoring,
  architecture, dependency, or frontend styling choices are unclear.
---

# Coding Quality and Conventions Directive

Follow these rules whenever writing, reviewing, or refactoring code. Consult this skill at the start of every project and whenever a coding choice is ambiguous.

## 1. Idiomatic Code Construction
- Write idiomatic code for the language in use.
- Review standard conventions for the target language so developers familiar with it can read the syntax naturally.

## 2. Easy-to-Understand One-Liner Comments
- Always comment code with clear, concise one-liners that explain what the code does or why it exists.
- Prefer plain language over jargon.

## 3. Modern Web App Security & Scope Isolation
- Follow modern web app security practices — invoke the installed `modern-web-guidance` skill for HTML, CSS, and client-side JavaScript tasks.
- Prevent leaks between global variables and private/localized variables.

## 4. Maximum 2 Layers of Conditional Nesting
- Never nest conditionals more than 2 layers deep (avoid `if` inside `if` inside `if`).
- When logic reaches a third layer, flatten it with early returns, guard clauses, or independent helper checks.

## 5. Use `const` for Deterministic Values
- Where the language supports `const`, use it for data that is known beforehand, deterministic, and does not change.

## 6. Avoid Monolithic Files
- Scope each file to a single, clear function or design goal.
- Name files in an obvious way that reflects their responsibility.

## 7. Healthy Third-Party Dependencies
- Avoid third-party libraries that are unmaintained, defunct, or deprecated.

## 8. Learn from Open-Source Examples
- Use open-source code examples to find informed, proven ways to solve problems.

## 9. Tiered Escalation When Stuck
- If a workhorse agent gets stuck on a logic or algorithmic problem, hand off to the next highest tier agent at medium effort until the problem is solved.

## 10. No Voodoo or Magical Code
- Never write tricks designed to fool systems in non-obvious ways or produce outcomes outside the original intent of the called methods.
- Code should do what it looks like it does.

## 11. Maintainable Frontend Design
- Break design into multiple stylesheets when necessary for easy maintenance.
- Use class names that make their purpose obvious.
- Keep visual measurements (viewport width, box sizes, gradients, spacing, etc.) explicit and numeric so any maintainer can easily find and modify them.

## 12. Test Important Changes End-to-End
- Whenever modifying or adding code that affects important logic (such as authentication, state transitions, persistence, or critical user workflows), test the real end-to-end flow—not only unit tests with mocks—to confirm there is no breakage in functionality or unexpected results.
