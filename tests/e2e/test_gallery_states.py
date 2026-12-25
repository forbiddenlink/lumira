"""What a visitor sees when a search is empty or the gallery cannot load."""

from playwright.sync_api import Page, expect


def test_see_all_work_leaves_an_empty_search(gallery_page: Page):
    search = gallery_page.locator("#search")
    search.fill("zzzz-no-such-work")
    button = gallery_page.get_by_role("button", name="See all work")
    expect(button).to_be_visible()

    button.click()

    expect(search).to_have_value("")
    expect(gallery_page.get_by_text("Nothing here for")).to_have_count(0)


def test_a_failed_load_offers_a_retry(gallery_page: Page):
    gallery_page.route(
        "**/api/images?*",
        lambda route: route.fulfill(status=500, json={"error": "down"}),
    )
    gallery_page.evaluate("loadImages()")
    alert = gallery_page.locator("#gallery [role=alert]")
    expect(alert).to_be_visible()

    gallery_page.unroute("**/api/images?*")
    alert.get_by_role("button", name="Try again").click()

    expect(alert).to_have_count(0)


def test_the_page_does_not_jump_while_it_loads(page: Page, base_url: str):
    page.set_viewport_size({"width": 412, "height": 823})
    page.goto(f"{base_url}/", wait_until="load")
    shifts = page.evaluate("""async () => {
        const shifts = [];
        const name = (node) => node?.id || node?.className || node?.nodeName;
        new PerformanceObserver((list) => {
            for (const e of list.getEntries()) {
                if (e.hadRecentInput) continue;
                shifts.push({
                    value: e.value,
                    moved: e.sources.map((s) =>
                        `${name(s.node)} ${s.previousRect.y} to ${s.currentRect.y}`),
                });
            }
        }).observe({ type: "layout-shift", buffered: true });
        await new Promise((done) => setTimeout(done, 2000));
        return shifts;
    }""")
    # 0.1 is the "good" limit for Cumulative Layout Shift.
    assert sum(s["value"] for s in shifts) < 0.1, shifts


def _open_with_auth(page: Page, base_url: str) -> None:
    page.route(
        "**/api/auth-mode",
        lambda route: route.fulfill(
            json={
                "auth_required": True,
                "dev_mode": False,
                "generation_available": True,
            }
        ),
    )
    page.goto(f"{base_url}/", wait_until="load")
    page.wait_for_selector(".gallery-item", state="attached")
    page.wait_for_function("_authRequired === true")


OWNER_TOOLS = (
    ".action-btn.delete, .bulk-delete-btn, .header-menu-btn, "
    "[data-action=showTemplatesModal]"
)


def test_a_visitor_is_not_offered_the_owners_tools(page: Page, base_url: str):
    prompts: list[str] = []
    page.on("dialog", lambda d: (prompts.append(d.message), d.dismiss()))
    _open_with_auth(page, base_url)

    for tool in page.locator(OWNER_TOOLS).all():
        expect(tool).to_have_css("display", "none")

    page.keyboard.press("f")
    page.wait_for_timeout(200)
    assert prompts == []


def test_a_visitor_can_only_share_what_is_published(page: Page, base_url: str):
    _open_with_auth(page, base_url)

    page.evaluate("allImages[0].is_public = false; openModal(allImages[0])")
    share = page.locator("#modal-actions [data-action=shareArtwork]")
    expect(share).to_have_css("display", "none")

    page.evaluate(
        "Object.assign(allImages[0], {is_public: true, share_id: 'abc'}); openModal(allImages[0])"
    )
    expect(share).not_to_have_css("display", "none")


def test_a_mood_in_the_link_cannot_add_markup(page: Page, base_url: str):
    page.route("**/api/images?*", lambda route: route.fulfill(json=[]))
    page.goto(
        f"{base_url}/?view=mood&mood=%3Cb%20id%3Dinjected%3Ex%3C/b%3E",
        wait_until="load",
    )
    expect(page.locator("#gallery .empty-state, #gallery .empty-wall")).to_be_visible()
    expect(page.locator("#injected")).to_have_count(0)


def test_the_owner_keeps_the_tools(page: Page, base_url: str):
    page.add_init_script("sessionStorage.setItem('lumira_api_key', 'e2e-key')")
    _open_with_auth(page, base_url)

    delete = page.locator(".action-btn.delete").first
    expect(delete).not_to_have_css("display", "none")
