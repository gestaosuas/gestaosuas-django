"""
Testes do app `directorates`.

Foco principal: o `DirectorateAccessMixin` (apps/accounts/mixins.py) foi ligado a
praticamente todas as views deste app nesta sessão (antes elas só tinham
`LoginRequiredMixin`). Isso introduziu controle de acesso por diretoria via dois
novos mixins locais:

- `DirectorateScopedMixin` — para views cujo `<dir_slug:pk>` na URL é a própria
  diretoria (ex: OscListView, VisitListView, WorkPlanCreateView...).
- `OscScopedMixin` / `VisitScopedMixin` / `WorkPlanScopedMixin` — para views cujo
  `<uuid:pk>` identifica um objeto (Osc/Visit/WorkPlan); o acesso é resolvido a
  partir da diretoria a que esse objeto pertence.

Também cobrimos o fluxo básico de CRUD de OSC/Visita/Plano de trabalho e o
`dir_slug` converter, e uma correção de bug real encontrada no diff
(`WorkPlanCreateView.form_valid` passou a setar `user_id`, campo NOT NULL no
banco que antes ficava sem valor).

Banco: TestCase roda em transação com rollback automático contra o banco de
dev real (settings.DATABASES["default"]["TEST"]["NAME"] aponta pro mesmo banco).
Nenhuma `Directorate` existente é criada/alterada/apagada — só lida via
`Directorate.objects.annotate(...).first()`. Osc/Visit/WorkPlan/FormDelegation
usados nos testes são sempre criados do zero dentro do teste.
"""
import uuid
from datetime import date, time, timedelta

from django.db.models import Count
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import Profile, ProfileDirectorate, User
from apps.directorates.models import Directorate, FormDelegation, Osc, Visit, WorkPlan
from apps.directorates.views import is_emendas_directorate, is_outros_directorate, is_subvencao_directorate

# WhiteNoise's CompressedManifestStaticFilesStorage (config/settings.py STORAGES)
# exige que `collectstatic` já tenha rodado (manifesto staticfiles.json). Como os
# testes rodam direto no host sem collectstatic, qualquer template que renderize
# de verdade (não apenas redirects) e referencie `{% static %}` quebraria com
# "Missing staticfiles manifest entry". Isso é puramente do ambiente de teste —
# trocamos para o storage simples só durante os testes deste módulo.
STATIC_TEST_STORAGES = {"staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}}


def _unique_username(prefix="testuser"):
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def set_visit_report(visit, report_type, data):
    """Grava Relatório Final/Parecer Conclusivo onde ele vive: na OSC em
    Subvenção (desde 2026-12-04), na própria visita nas demais diretorias."""
    from apps.directorates.views import get_report_owner
    owner = get_report_owner(visit, report_type)
    setattr(owner, report_type, data)
    owner.save()


def make_user(role="user", primary_directorate=None, linked_directorate=None, is_superuser=False):
    """Cria um User + Profile de teste. Nunca reaproveita usuários reais do banco."""
    user = User.objects.create_user(
        username=_unique_username(),
        email=f"{_unique_username()}@example.com",
        password="testpass123",
        is_superuser=is_superuser,
    )
    Profile.objects.create(
        user=user,
        full_name="Usuario de Teste",
        role=role,
        primary_directorate=primary_directorate,
    )
    if linked_directorate is not None:
        ProfileDirectorate.objects.create(profile=user.profile, directorate=linked_directorate)
    return user


@override_settings(STORAGES=STATIC_TEST_STORAGES)
class DirectoratesTestBase(TestCase):
    """Diretoria compartilhada: a que tem mais OSCs cadastradas (dado real, nunca
    modificado — só lido)."""

    @classmethod
    def setUpTestData(cls):
        cls.directorate = (
            Directorate.objects.annotate(n_oscs=Count("oscs")).order_by("-n_oscs", "name").first()
        )
        cls.other_directorate = (
            Directorate.objects.exclude(pk=cls.directorate.pk)
            .annotate(n_oscs=Count("oscs"))
            .order_by("-n_oscs", "name")
            .first()
        )
        # `cls.directorate`/`cls.other_directorate` (as 2 com mais OSCs neste
        # banco de dev real) sao ambas Subvencao/Emendas e Fundos - qualquer
        # teste que precise de uma diretoria FORA do grupo com a regra de
        # colegas-se-veem (2026-08-19) deve usar esta em vez de assumir que
        # `cls.directorate` serve.
        cls.non_subvencao_directorate = next(
            (d for d in Directorate.objects.order_by("name") if not is_subvencao_directorate(d)),
            None,
        )

    def make_osc(self, name="OSC de Teste", directorate=None):
        return Osc.objects.create(
            id=uuid.uuid4(),
            name=name,
            directorate=directorate or self.directorate,
        )

    def make_visit(self, osc=None, directorate=None, user=None):
        return Visit.objects.create(
            id=uuid.uuid4(),
            osc=osc or self.make_osc(),
            directorate=directorate or self.directorate,
            visit_date=date.today(),
            visit_time=time(9, 0),
            user_id=user.pk if user else None,
        )

    def make_work_plan(self, osc=None, directorate=None, user=None):
        owner = user or make_user()
        return WorkPlan.objects.create(
            osc=osc or self.make_osc(),
            directorate=directorate or self.directorate,
            title="Plano de Teste",
            user_id=owner.pk,
        )


class DirectorateSlugConverterTests(DirectoratesTestBase):
    """Testa o `dir_slug` converter (apps/core/converters.py) via as URLs reais do app."""

    def test_reverse_with_uuid_pk_produces_friendly_slug_url(self):
        url = reverse("directorates:osc-list", kwargs={"pk": self.directorate.pk})
        self.assertIn(self.directorate.slug, url)
        self.assertNotIn(str(self.directorate.pk), url)

    def test_request_with_friendly_slug_path_resolves_to_directorate(self):
        """to_python() deve casar o slug amigável com a Directorate certa
        percorrendo e normalizando os nomes (NFD + lowercase + hifens)."""
        admin = make_user(role="admin")
        self.client.force_login(admin)
        url = f"/directorias/{self.directorate.slug}/oscs/"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["directorate"].pk, self.directorate.pk)

    def test_request_with_raw_uuid_path_still_works(self):
        admin = make_user(role="admin")
        self.client.force_login(admin)
        url = f"/directorias/{self.directorate.pk}/oscs/"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_reverse_with_non_uuid_string_pk_does_not_crash(self):
        """Regressão do bug corrigido em 2026-07: DirectorateSlugConverter.to_url()
        só capturava (ValueError, TypeError) ao tentar `Directorate.objects.filter(pk=value)`
        com uma string não-UUID, mas o Django atual levanta ValidationError
        nesse caso — reverse() quebrava sem tratamento sempre que algum código
        passasse uma string arbitrária (não UUID, não instância de Directorate)
        como kwarg pk. Corrigido adicionando ValidationError ao except."""
        url = reverse("directorates:osc-list", kwargs={"pk": "string-que-nao-e-uuid"})
        self.assertEqual(url, "/directorias/string-que-nao-e-uuid/oscs/")

    def test_unknown_slug_redirects_regular_user_to_landing_instead_of_404(self):
        """Slug que não bate com nenhuma Directorate: to_python() retorna a
        string crua (comentário do próprio converter: 'Fallback to string if
        not found, though views might fail later'). Isso NÃO vira um 404
        limpo: DirectorateScopedMixin.get_directorate() faz
        `Directorate.objects.filter(pk=<string-invalida>)`, que levanta
        ValidationError (pk é UUIDField) — capturado pelo `except Exception`
        genérico de DirectorateAccessMixin.dispatch() e tratado como se fosse
        "diretoria não encontrada", redirecionando para core:landing.
        (Para admin/superuser, que pulam esse except, um slug totalmente
        desconhecido ainda pode virar 500 — ver debito técnico #10 no
        CLAUDE.md sobre ValidationError não capturada em get_directorate()
        para pk malformado; o caso de UUID válido mas inexistente já foi
        corrigido, ver DirectorateAccessMixinTests.test_nonexistent_directorate_gives_clean_404_for_admin.)"""
        user = make_user(role="user")
        self.client.force_login(user)
        response = self.client.get(
            "/directorias/esta-diretoria-nao-existe/oscs/", follow=False
        )
        self.assertRedirects(response, reverse("core:landing"), fetch_redirect_response=False)


class DirectorateAccessMixinTests(DirectoratesTestBase):
    """Cobre o comportamento novo introduzido pelo diff: DirectorateAccessMixin
    aplicado via DirectorateScopedMixin em views antes protegidas só por
    LoginRequiredMixin."""

    def _osc_list_url(self, directorate=None):
        return reverse("directorates:osc-list", kwargs={"pk": (directorate or self.directorate).pk})

    def test_anonymous_user_redirected_to_login(self):
        response = self.client.get(self._osc_list_url())
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith(reverse("accounts:login")))

    def test_user_with_no_directorate_link_is_denied(self):
        user = make_user(role="user")
        self.client.force_login(user)
        response = self.client.get(self._osc_list_url(), follow=False)
        self.assertRedirects(response, reverse("core:landing"), fetch_redirect_response=False)

    def test_user_with_primary_directorate_is_allowed(self):
        user = make_user(role="agente", primary_directorate=self.directorate)
        self.client.force_login(user)
        response = self.client.get(self._osc_list_url())
        self.assertEqual(response.status_code, 200)

    def test_user_with_secondary_linked_directorate_is_allowed(self):
        user = make_user(role="agente", linked_directorate=self.directorate)
        self.client.force_login(user)
        response = self.client.get(self._osc_list_url())
        self.assertEqual(response.status_code, 200)

    def test_diretor_linked_only_to_a_different_directorate_is_denied(self):
        user = make_user(role="diretor", primary_directorate=self.other_directorate)
        self.client.force_login(user)
        response = self.client.get(self._osc_list_url(), follow=False)
        self.assertRedirects(response, reverse("core:landing"), fetch_redirect_response=False)

    def test_admin_role_bypasses_directorate_link_requirement(self):
        user = make_user(role="admin")  # sem primary_directorate nem link algum
        self.client.force_login(user)
        response = self.client.get(self._osc_list_url())
        self.assertEqual(response.status_code, 200)

    def test_superuser_bypasses_directorate_link_requirement(self):
        user = make_user(role="user", is_superuser=True)
        self.client.force_login(user)
        response = self.client.get(self._osc_list_url())
        self.assertEqual(response.status_code, 200)

    def test_nonexistent_directorate_redirects_regular_user_to_landing(self):
        user = make_user(role="user")
        self.client.force_login(user)
        fake_pk = uuid.uuid4()
        response = self.client.get(
            reverse("directorates:osc-list", kwargs={"pk": fake_pk}), follow=False
        )
        self.assertRedirects(response, reverse("core:landing"), fetch_redirect_response=False)

    def test_nonexistent_directorate_gives_clean_404_for_admin(self):
        """Regressão do bug corrigido em 2026-07: DirectorateAccessMixin.dispatch()
        só chamava get_directorate() (que faz o 404 amigável) para usuários
        não-admin — admin/superuser pulavam direto pro super().dispatch(). Só
        que OscListView.get_context_data() fazia um SEGUNDO lookup redundante
        com `Directorate.objects.get(pk=self.kwargs["pk"])` (sem
        get_object_or_404), sem proteção nenhuma. Resultado: um admin acessando
        uma diretoria inexistente recebia uma Directorate.DoesNotExist não
        tratada (500). Corrigido trocando esse lookup redundante por
        `self.get_directorate()` (mesmo método já usado por dispatch(), que
        levanta Http404 de forma limpa) em OscListView/VisitListView/
        WorkPlanListView/MonitoringReportListView/WorkPlanCreateView/
        OscCreateView — as 6 ocorrências desse padrão no app."""
        admin = make_user(role="admin")
        self.client.force_login(admin)
        fake_pk = uuid.uuid4()
        response = self.client.get(reverse("directorates:osc-list", kwargs={"pk": fake_pk}))
        self.assertEqual(response.status_code, 404)


class ObjectScopedAccessMixinTests(DirectoratesTestBase):
    """Cobre OscScopedMixin/VisitScopedMixin/WorkPlanScopedMixin: views cujo
    <uuid:pk> identifica o objeto, não a diretoria — o acesso deve ser resolvido
    a partir de `objeto.directorate`."""

    def test_osc_update_forbidden_for_non_admin_with_directorate_access(self):
        """OSC vira admin-only pra criar/editar/excluir (2026-07-29, decisão
        explícita do usuário) — diretor/agente perdem acesso mesmo tendo
        vínculo com a diretoria da OSC. O dispatch() de admin em
        OscUpdateView roda antes de OscScopedMixin, então nem chega a
        resolver a diretoria do objeto."""
        osc = self.make_osc()
        user = make_user(role="agente", primary_directorate=self.directorate)
        self.client.force_login(user)
        response = self.client.get(reverse("directorates:osc-update", kwargs={"pk": osc.pk}))
        self.assertEqual(response.status_code, 403)

    def test_osc_update_denied_for_user_without_directorate_access(self):
        osc = self.make_osc()
        user = make_user(role="agente", primary_directorate=self.other_directorate)
        self.client.force_login(user)
        response = self.client.get(
            reverse("directorates:osc-update", kwargs={"pk": osc.pk}), follow=False
        )
        self.assertEqual(response.status_code, 403)

    def test_osc_update_nonexistent_object_is_forbidden_before_lookup_for_regular_user(self):
        """O guard de admin em OscUpdateView.dispatch() roda antes de
        OscScopedMixin resolver o objeto — um não-admin recebe 403 mesmo
        para um pk inexistente, sem nunca chegar no get_object_or_404."""
        user = make_user(role="user")
        self.client.force_login(user)
        response = self.client.get(
            reverse("directorates:osc-update", kwargs={"pk": uuid.uuid4()}), follow=False
        )
        self.assertEqual(response.status_code, 403)

    def test_osc_update_nonexistent_object_is_clean_404_for_admin(self):
        """Ao contrário do bug em OscListView, aqui o admin recebe um 404 de
        verdade (sem crash) porque get_object() usa get_scoped_object(), que
        chama get_object_or_404 corretamente."""
        admin = make_user(role="admin")
        self.client.force_login(admin)
        response = self.client.get(
            reverse("directorates:osc-update", kwargs={"pk": uuid.uuid4()})
        )
        self.assertEqual(response.status_code, 404)

    def test_visit_scoped_view_denied_for_user_without_access(self):
        visit = self.make_visit()
        user = make_user(role="agente", primary_directorate=self.other_directorate)
        self.client.force_login(user)
        response = self.client.get(
            reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk}), follow=False
        )
        self.assertRedirects(response, reverse("core:landing"), fetch_redirect_response=False)

    def test_visit_scoped_view_allowed_for_user_with_access(self):
        user = make_user(role="agente", primary_directorate=self.directorate)
        visit = self.make_visit(user=user)
        self.client.force_login(user)
        response = self.client.get(
            reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk})
        )
        self.assertEqual(response.status_code, 200)

    def test_visit_access_denied_for_agente_not_owner_not_delegated(self):
        """VisitAccessMixin (2026-07-25): agente com acesso a diretoria mas
        sem ser dono nem delegado nao pode nem visualizar a visita alheia -
        EXCETO em Subvencao/Emendas e Fundos, onde agentes da mesma
        diretoria passaram a se enxergar/editar entre si (2026-08-19, ver
        VisitAccessMixinSubvencaoPeerTests abaixo). Usa uma diretoria fora
        desse grupo pra isolar o caso "sem nenhuma relacao especial" -
        `self.directorate`/`self.other_directorate` (as com mais OSCs no
        banco de dev real) sao ambas do grupo Subvencao/Emendas."""
        if not self.non_subvencao_directorate:
            self.skipTest("Nenhuma diretoria fora de Subvencao/Emendas e Fundos encontrada no banco de teste.")
        owner = make_user(role="agente", primary_directorate=self.non_subvencao_directorate)
        osc = self.make_osc(directorate=self.non_subvencao_directorate)
        visit = self.make_visit(osc=osc, directorate=self.non_subvencao_directorate, user=owner)
        other_agente = make_user(role="agente", primary_directorate=self.non_subvencao_directorate)
        self.client.force_login(other_agente)
        response = self.client.get(
            reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk})
        )
        self.assertEqual(response.status_code, 403)

    def test_visit_access_allowed_for_delegated_agente(self):
        owner = make_user(role="agente", primary_directorate=self.directorate)
        visit = self.make_visit(user=owner)
        delegate = make_user(role="agente", primary_directorate=self.directorate)
        FormDelegation.objects.create(id=uuid.uuid4(), visit=visit, user_id=delegate.pk, delegated_by=owner.pk)
        self.client.force_login(delegate)
        response = self.client.get(
            reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk})
        )
        self.assertEqual(response.status_code, 200)

    def test_visit_access_diretor_view_only_on_others_visit(self):
        """Diretor visualiza (GET) a visita de um agente, mas nao consegue
        salvar (POST) - so visitas que ele mesmo criou sao editaveis."""
        owner = make_user(role="agente", primary_directorate=self.directorate)
        visit = self.make_visit(user=owner)
        diretor = make_user(role="diretor", primary_directorate=self.directorate)
        self.client.force_login(diretor)
        get_response = self.client.get(
            reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk})
        )
        self.assertEqual(get_response.status_code, 200)
        post_response = self.client.post(
            reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk}),
            {"status": "draft", "observacoes": "tentativa", "recomendacoes": ""},
        )
        self.assertEqual(post_response.status_code, 403)

    def test_visit_access_diretor_full_access_on_own_visit(self):
        diretor = make_user(role="diretor", primary_directorate=self.directorate)
        visit = self.make_visit(user=diretor)
        self.client.force_login(diretor)
        get_response = self.client.get(
            reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk})
        )
        self.assertEqual(get_response.status_code, 200)
        post_response = self.client.post(
            reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk}),
            {"status": "draft", "observacoes": "diretor editando a propria", "recomendacoes": ""},
        )
        self.assertEqual(post_response.status_code, 302)

    def test_visit_access_admin_bypasses_ownership(self):
        owner = make_user(role="agente", primary_directorate=self.directorate)
        visit = self.make_visit(user=owner)
        admin = make_user(role="admin")
        self.client.force_login(admin)
        response = self.client.get(
            reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk})
        )
        self.assertEqual(response.status_code, 200)

    def test_work_plan_scoped_view_denied_for_user_without_access(self):
        """Plano de Trabalho também virou admin-only pra gerenciar
        (2026-07-29) — o guard de admin em WorkPlanUpdateView.dispatch()
        bloqueia antes mesmo de checar a diretoria do plano."""
        plan = self.make_work_plan()
        user = make_user(role="agente", primary_directorate=self.other_directorate)
        self.client.force_login(user)
        response = self.client.get(
            reverse("directorates:plan-update", kwargs={"pk": plan.pk}), follow=False
        )
        self.assertEqual(response.status_code, 403)


class VisitAccessMixinSubvencaoPeerTests(DirectoratesTestBase):
    """2026-08-19, pedido explicito do usuario: "somente em monitoramento, no
    caso em emendas e fundos e subvencao, as visitas criadas por um agente da
    mesma diretoria, pode ser visto e editado por outros agentes da mesma
    diretoria (semelhante ao que o Diretor ve)". `self.directorate` (a com
    mais OSCs no banco de dev real) e "Subvencao" - usado diretamente aqui
    pra validar contra dado real, com skip se isso mudar no futuro."""

    def setUp(self):
        if not is_subvencao_directorate(self.directorate):
            self.skipTest("A diretoria com mais OSCs no banco de teste não é mais Subvenção/Emendas e Fundos.")

    def test_agente_can_view_and_edit_coworkers_visit(self):
        """Diferente do diretor (so leitura em visita alheia - ver
        test_visit_access_diretor_view_only_on_others_visit acima), o agente
        ganha edicao completa na visita de um colega da mesma diretoria."""
        owner = make_user(role="agente", primary_directorate=self.directorate)
        visit = self.make_visit(user=owner)
        coworker = make_user(role="agente", primary_directorate=self.directorate)
        self.client.force_login(coworker)
        get_response = self.client.get(
            reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk})
        )
        self.assertEqual(get_response.status_code, 200)
        post_response = self.client.post(
            reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk}),
            {"status": "draft", "observacoes": "colega editando", "recomendacoes": ""},
        )
        self.assertEqual(post_response.status_code, 302)

    def test_agente_still_denied_for_admin_created_visit(self):
        """Mesma exclusao ja aplicada pro diretor: visita de admin nao conta
        como "de um agente", mesmo dentro de Subvencao/Emendas e Fundos."""
        admin = make_user(role="admin")
        visit = self.make_visit(user=admin)
        agente = make_user(role="agente", primary_directorate=self.directorate)
        self.client.force_login(agente)
        response = self.client.get(
            reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk})
        )
        self.assertEqual(response.status_code, 403)

    def test_agente_sees_coworkers_visit_in_visit_list(self):
        owner = make_user(role="agente", primary_directorate=self.directorate)
        visit = self.make_visit(user=owner)
        coworker = make_user(role="agente", primary_directorate=self.directorate)
        self.client.force_login(coworker)
        response = self.client.get(
            reverse("directorates:visit-list", kwargs={"pk": self.directorate.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(visit, response.context["visits"])

    def test_agente_sees_coworkers_report_in_report_list(self):
        owner = make_user(role="agente", primary_directorate=self.directorate)
        visit = self.make_visit(user=owner)
        coworker = make_user(role="agente", primary_directorate=self.directorate)
        self.client.force_login(coworker)
        response = self.client.get(
            reverse("directorates:report-list", kwargs={"pk": self.directorate.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(visit, response.context["visits"])

    def test_agente_sees_admin_created_visit_when_delegated(self):
        """Regressao real 2026-08-20: a exclusao de visitas admin-criadas
        (test_agente_still_denied_for_admin_created_visit acima) tinha virado
        absoluta - nem uma delegacao explicita (FormDelegation) conseguia
        furar ela, quebrando o caso de uso mais comum de delegacao (admin cria
        a visita e delega pra um agente preencher). Reportado pelo usuario em
        producao ("tentamos delegar a um agente, mas parece que nao
        funcionou")."""
        admin = make_user(role="admin")
        visit = self.make_visit(user=admin)
        agente = make_user(role="agente", primary_directorate=self.directorate)
        FormDelegation.objects.create(
            id=uuid.uuid4(), visit=visit, user_id=agente.pk, delegated_by=admin.pk,
        )
        self.client.force_login(agente)

        list_response = self.client.get(
            reverse("directorates:visit-list", kwargs={"pk": self.directorate.pk})
        )
        self.assertIn(visit, list_response.context["visits"])

        report_response = self.client.get(
            reverse("directorates:report-list", kwargs={"pk": self.directorate.pk})
        )
        self.assertIn(visit, report_response.context["visits"])

        access_response = self.client.get(
            reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk})
        )
        self.assertEqual(access_response.status_code, 200)


class OscCrudTests(DirectoratesTestBase):
    def test_osc_create_view_forbidden_for_diretor_and_agente(self):
        """Cadastrar OSC virou admin-only (2026-07-29, decisão explícita do
        usuário) — diretor e agente perdem acesso mesmo tendo vínculo com a
        diretoria."""
        url = reverse("directorates:osc-create", kwargs={"pk": self.directorate.pk})
        for role in ("diretor", "agente"):
            user = make_user(role=role, primary_directorate=self.directorate)
            self.client.force_login(user)
            response = self.client.get(url)
            self.assertEqual(response.status_code, 403)

    def test_osc_create_view_creates_osc_scoped_to_directorate(self):
        admin = make_user(role="admin")
        self.client.force_login(admin)
        url = reverse("directorates:osc-create", kwargs={"pk": self.directorate.pk})
        unique_name = f"OSC Criada {uuid.uuid4().hex[:8]}"
        response = self.client.post(
            url,
            {
                "name": unique_name,
                "activity_type": "",
                "cep": "",
                "address": "",
                "number": "",
                "neighborhood": "",
                "phone": "",
                "subsidized_count": "0",
                "subsidized_type": "number",
            },
        )
        self.assertEqual(response.status_code, 302)
        osc = Osc.objects.get(name=unique_name)
        self.assertEqual(osc.directorate_id, self.directorate.pk)
        self.assertIsNotNone(osc.id)

    def test_osc_create_view_conforme_demanda_sets_subsidized_count_minus_one(self):
        admin = make_user(role="admin")
        self.client.force_login(admin)
        url = reverse("directorates:osc-create", kwargs={"pk": self.directorate.pk})
        unique_name = f"OSC Demanda {uuid.uuid4().hex[:8]}"
        self.client.post(
            url,
            {
                "name": unique_name,
                "activity_type": "",
                "cep": "",
                "address": "",
                "number": "",
                "neighborhood": "",
                "phone": "",
                "subsidized_count": "0",
                "subsidized_type": "demand",
            },
        )
        osc = Osc.objects.get(name=unique_name)
        self.assertEqual(osc.subsidized_count, -1)

    def test_osc_update_view_updates_existing_osc(self):
        osc = self.make_osc(name="Nome Original")
        admin = make_user(role="admin")
        self.client.force_login(admin)
        url = reverse("directorates:osc-update", kwargs={"pk": osc.pk})
        response = self.client.post(
            url,
            {
                "name": "Nome Atualizado",
                "activity_type": "",
                "cep": "",
                "address": "",
                "number": "",
                "neighborhood": "",
                "phone": "",
                "subsidized_count": "5",
                "subsidized_type": "number",
            },
        )
        self.assertEqual(response.status_code, 302)
        osc.refresh_from_db()
        self.assertEqual(osc.name, "Nome Atualizado")
        self.assertEqual(osc.subsidized_count, 5)

    def test_osc_delete_view_forbidden_for_regular_user(self):
        osc = self.make_osc()
        user = make_user(role="agente", primary_directorate=self.directorate)
        self.client.force_login(user)
        response = self.client.post(reverse("directorates:osc-delete", kwargs={"pk": osc.pk}))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Osc.objects.filter(pk=osc.pk).exists())

    def test_osc_delete_view_allowed_for_admin(self):
        osc = self.make_osc()
        admin = make_user(role="admin")
        self.client.force_login(admin)
        response = self.client.post(reverse("directorates:osc-delete", kwargs={"pk": osc.pk}))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Osc.objects.filter(pk=osc.pk).exists())

    def test_osc_delete_view_forbidden_for_diretor(self):
        """Excluir OSC virou admin-only (2026-07-29) — diretor perdeu o
        acesso que tinha antes (era admin/diretor)."""
        osc = self.make_osc()
        diretor = make_user(role="diretor", primary_directorate=self.directorate)
        self.client.force_login(diretor)
        response = self.client.post(reverse("directorates:osc-delete", kwargs={"pk": osc.pk}))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Osc.objects.filter(pk=osc.pk).exists())


class WorkPlanCrudTests(DirectoratesTestBase):
    """WorkPlanCreateView.form_valid() ganhou `form.instance.user_id =
    self.request.user.pk` neste diff. A coluna work_plans.user_id é NOT NULL no
    banco real (confirmado via information_schema) mas o campo do model é
    `null=True, blank=True` — ou seja, sem essa linha o INSERT quebra com
    IntegrityError. Este teste teria falhado antes da correção.

    Ator trocado de agente pra admin em 2026-07-29: WorkPlanCreateView virou
    admin-only (ver OscCrudTests/WorkPlanCrudTests acima) — o teste de
    regressão do user_id continua válido, só que só é alcançável por admin
    agora."""

    def test_work_plan_create_view_forbidden_for_diretor_and_agente(self):
        url = reverse("directorates:plan-create", kwargs={"pk": self.directorate.pk})
        for role in ("diretor", "agente"):
            user = make_user(role=role, primary_directorate=self.directorate)
            self.client.force_login(user)
            response = self.client.get(url)
            self.assertEqual(response.status_code, 403)

    def test_work_plan_create_view_sets_user_id_from_request_user(self):
        osc = self.make_osc()
        user = make_user(role="admin")
        self.client.force_login(user)
        url = reverse("directorates:plan-create", kwargs={"pk": self.directorate.pk})
        response = self.client.post(
            url,
            {
                "title": "Plano Novo",
                "content": "[]",
                "status": "draft",
                "osc": str(osc.pk),
            },
        )
        self.assertEqual(response.status_code, 302)
        plan = WorkPlan.objects.get(title="Plano Novo", osc=osc)
        self.assertEqual(plan.user_id, user.pk)
        self.assertEqual(plan.directorate_id, self.directorate.pk)

    def test_work_plan_create_view_works_for_user_never_in_legacy_auth_users(self):
        """Regressão do bug corrigido em 2026-07: `work_plans.user_id` tinha uma
        FK viva para o schema legado `auth.users` (Supabase), então qualquer
        usuário Django criado depois da migração original (nunca presente em
        `auth.users`) quebrava com IntegrityError ao salvar um Plano de
        Trabalho. `scripts/migrate_to_pure_pg.sql` (Passo 7) repontou a FK para
        `accounts_user`; este teste usa um usuário "puro" (nunca inserido em
        auth.users) para garantir que o fluxo funciona sem o workaround que
        existia aqui antes."""
        osc = self.make_osc()
        user = make_user(role="admin")
        self.client.force_login(user)
        url = reverse("directorates:plan-create", kwargs={"pk": self.directorate.pk})
        response = self.client.post(
            url,
            {
                "title": "Plano De Usuario Novo",
                "content": "[]",
                "status": "draft",
                "osc": str(osc.pk),
            },
        )
        self.assertEqual(response.status_code, 302)
        plan = WorkPlan.objects.get(title="Plano De Usuario Novo", osc=osc)
        self.assertEqual(plan.user_id, user.pk)

    def test_work_plan_update_view_updates_title(self):
        plan = self.make_work_plan()
        admin = make_user(role="admin")
        self.client.force_login(admin)
        url = reverse("directorates:plan-update", kwargs={"pk": plan.pk})
        response = self.client.post(
            url,
            {"title": "Titulo Editado", "content": "[]", "status": "finalized"},
        )
        self.assertEqual(response.status_code, 302)
        plan.refresh_from_db()
        self.assertEqual(plan.title, "Titulo Editado")
        self.assertEqual(plan.status, "finalized")

    def test_work_plan_delete_view_forbidden_for_regular_user(self):
        plan = self.make_work_plan()
        user = make_user(role="agente", primary_directorate=self.directorate)
        self.client.force_login(user)
        response = self.client.post(reverse("directorates:plan-delete", kwargs={"pk": plan.pk}))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(WorkPlan.objects.filter(pk=plan.pk).exists())

    def test_work_plan_delete_view_allowed_for_admin(self):
        plan = self.make_work_plan()
        admin = make_user(role="admin")
        self.client.force_login(admin)
        response = self.client.post(reverse("directorates:plan-delete", kwargs={"pk": plan.pk}))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(WorkPlan.objects.filter(pk=plan.pk).exists())


class WorkPlanContentXssTests(DirectoratesTestBase):
    """plan_form.html injetava `{{ object.content|default:"[]"|safe }}` cru
    dentro de um <script> (XSS confirmado, 2026-07-29) — trocado por
    `plan_content_json|json_script:"plan-content-data"` + JSON.parse. Um
    `content` malicioso não deve conseguir fechar a tag <script> nem
    executar como HTML/JS fora do JSON."""

    PAYLOAD = [{"text": "</script><script>window.__xss=1</script>"}]

    def test_malicious_content_does_not_break_out_of_script_tag(self):
        plan = self.make_work_plan()
        plan.content = self.PAYLOAD
        plan.save()
        admin = make_user(role="admin")
        self.client.force_login(admin)
        response = self.client.get(reverse("directorates:plan-update", kwargs={"pk": plan.pk}))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertNotIn("<script>window.__xss=1</script>", html)
        self.assertIn('id="plan-content-data"', html)
        self.assertIn("JSON.parse", html)


class VisitFlowTests(DirectoratesTestBase):
    def test_visit_create_view_draft_flow(self):
        osc = self.make_osc()
        user = make_user(role="agente", primary_directorate=self.directorate)
        self.client.force_login(user)
        url = reverse("directorates:visit-create", kwargs={"pk": self.directorate.pk})
        response = self.client.post(
            url,
            {
                "osc": str(osc.pk),
                "status": "draft",
                "identificacao[visit_date_1]": date.today().isoformat(),
            },
        )
        self.assertEqual(response.status_code, 302)
        visit = Visit.objects.filter(osc=osc, directorate=self.directorate).latest("created_at")
        self.assertEqual(visit.status, "draft")
        self.assertEqual(visit.identificacao.get("registered_by_username"), user.get_username())
        self.assertEqual(visit.user_id, user.pk)

    def test_visit_create_view_owner_can_access_own_visit_afterwards(self):
        """Regressao 2026-07-25: VisitCreateView nao setava user_id, entao o
        agente que acabou de criar a visita ficava bloqueado (403) ao tentar
        abrir o proprio instrumental logo em seguida - VisitAccessMixin exige
        dono/delegado. Reportado pelo usuario em producao/dev apos o deploy."""
        osc = self.make_osc()
        user = make_user(role="agente", primary_directorate=self.directorate)
        self.client.force_login(user)
        create_url = reverse("directorates:visit-create", kwargs={"pk": self.directorate.pk})
        self.client.post(
            create_url,
            {
                "osc": str(osc.pk),
                "status": "draft",
                "identificacao[visit_date_1]": date.today().isoformat(),
            },
        )
        visit = Visit.objects.filter(osc=osc, directorate=self.directorate).latest("created_at")
        response = self.client.get(reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk}))
        self.assertEqual(response.status_code, 200)

    def test_visit_create_view_without_osc_shows_error_and_redirects_back(self):
        user = make_user(role="agente", primary_directorate=self.directorate)
        self.client.force_login(user)
        url = reverse("directorates:visit-create", kwargs={"pk": self.directorate.pk})
        response = self.client.post(url, {"status": "draft"})
        self.assertEqual(response.status_code, 302)
        self.assertIn(
            reverse("directorates:visit-create", kwargs={"pk": self.directorate.pk}),
            response.url,
        )

    def test_visit_delete_view_forbidden_for_regular_user(self):
        visit = self.make_visit()
        user = make_user(role="agente", primary_directorate=self.directorate)
        self.client.force_login(user)
        response = self.client.post(reverse("directorates:visit-delete", kwargs={"pk": visit.pk}))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Visit.objects.filter(pk=visit.pk).exists())

    def test_visit_delete_view_allowed_for_admin(self):
        visit = self.make_visit()
        admin = make_user(role="admin")
        self.client.force_login(admin)
        response = self.client.post(reverse("directorates:visit-delete", kwargs={"pk": visit.pk}))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Visit.objects.filter(pk=visit.pk).exists())


class VisitDelegateViewTests(DirectoratesTestBase):
    """Ator trocado de diretor pra admin nestes testes (2026-08-20) - estavam
    desatualizados desde o commit 191e915 (2026-08-16), que restringiu
    VisitDelegateView.dispatch() de "admin ou diretor" pra admin-only; os
    testes que esperavam 302 pra um diretor delegando estavam falhando
    silenciosamente há um mês (confirmado rodando a suite antes desta
    correção)."""

    def test_delegate_to_users_creates_form_delegations(self):
        visit = self.make_visit()
        admin = make_user(role="admin")
        target_user = make_user(role="agente", primary_directorate=self.directorate)
        self.client.force_login(admin)
        url = reverse("directorates:visit-delegate", kwargs={"pk": visit.pk})
        response = self.client.post(url, {"user_ids": [str(target_user.pk)]})
        self.assertEqual(response.status_code, 302)
        delegation = FormDelegation.objects.get(visit=visit, user_id=target_user.pk)
        self.assertEqual(delegation.delegated_by, admin.pk)

    def test_delegate_replaces_previous_delegations(self):
        visit = self.make_visit()
        admin = make_user(role="admin")
        first_target = make_user(role="agente", primary_directorate=self.directorate)
        second_target = make_user(role="agente", primary_directorate=self.directorate)
        self.client.force_login(admin)
        url = reverse("directorates:visit-delegate", kwargs={"pk": visit.pk})

        self.client.post(url, {"user_ids": [str(first_target.pk)]})
        self.assertEqual(FormDelegation.objects.filter(visit=visit).count(), 1)

        self.client.post(url, {"user_ids": [str(second_target.pk)]})
        delegations = FormDelegation.objects.filter(visit=visit)
        self.assertEqual(delegations.count(), 1)
        self.assertEqual(delegations.first().user_id, second_target.pk)

    def test_delegate_denied_for_diretor_role(self):
        """VisitDelegateView (2026-08-16): delegar virou admin-only - antes
        diretor tambem podia, agora nao pode mais, mesmo sendo diretor da
        mesma diretoria da visita (acesso a diretoria nao é o que bloqueia
        aqui - é o papel)."""
        visit = self.make_visit()
        diretor = make_user(role="diretor", primary_directorate=self.directorate)
        self.client.force_login(diretor)
        url = reverse("directorates:visit-delegate", kwargs={"pk": visit.pk})
        response = self.client.post(url, {"user_ids": []})
        self.assertEqual(response.status_code, 403)

    def test_delegate_denied_for_agente_role(self):
        """VisitDelegateView (2026-07-25, reforçado 2026-08-16): só admin
        pode delegar, mesmo um agente com acesso normal à diretoria não
        pode."""
        visit = self.make_visit()
        agente = make_user(role="agente", primary_directorate=self.directorate)
        self.client.force_login(agente)
        url = reverse("directorates:visit-delegate", kwargs={"pk": visit.pk})
        response = self.client.post(url, {"user_ids": []})
        self.assertEqual(response.status_code, 403)

    def test_delegate_success_shows_confirmation_message(self):
        """Pedido explicito do usuario 2026-08-24 (testado em Emendas e
        Fundos, mas a view e compartilhada por Subvencao/Emendas/Outros): a
        view nunca dava nenhum feedback - so um redirect silencioso - entao
        o admin nao tinha como saber se a delegacao funcionou."""
        visit = self.make_visit()
        admin = make_user(role="admin")
        target_user = make_user(role="agente", primary_directorate=self.directorate)
        self.client.force_login(admin)
        url = reverse("directorates:visit-delegate", kwargs={"pk": visit.pk})
        response = self.client.post(url, {"user_ids": [str(target_user.pk)]}, follow=True)
        messages_followed = list(response.context["messages"])
        self.assertTrue(any("delegada com sucesso" in str(m) for m in messages_followed))
        self.assertTrue(any(m.tags == "success" for m in messages_followed))

    def test_delegate_with_no_users_selected_shows_removal_message(self):
        """Selecionar nenhum usuario e enviar e um jeito valido de LIMPAR as
        delegacoes existentes (comportamento pre-existente da view) - nao e
        uma falha, entao a mensagem e distinta de erro."""
        visit = self.make_visit()
        admin = make_user(role="admin")
        target_user = make_user(role="agente", primary_directorate=self.directorate)
        FormDelegation.objects.create(id=uuid.uuid4(), visit=visit, user_id=target_user.pk, delegated_by=admin.pk)
        self.client.force_login(admin)
        url = reverse("directorates:visit-delegate", kwargs={"pk": visit.pk})
        response = self.client.post(url, {"user_ids": []}, follow=True)
        messages_followed = list(response.context["messages"])
        self.assertTrue(any("removidas" in str(m) for m in messages_followed))
        self.assertTrue(any(m.tags == "success" for m in messages_followed))
        self.assertFalse(FormDelegation.objects.filter(visit=visit).exists())

    def test_delegate_with_nonexistent_user_id_shows_error_and_does_not_delegate(self):
        """UUID que nao corresponde a nenhum Profile real (ex.: POST
        adulterado) - a view detecta e reporta falha, sem criar uma
        FormDelegation fantasma apontando pra ninguem."""
        visit = self.make_visit()
        admin = make_user(role="admin")
        self.client.force_login(admin)
        url = reverse("directorates:visit-delegate", kwargs={"pk": visit.pk})
        fake_id = str(uuid.uuid4())
        response = self.client.post(url, {"user_ids": [fake_id]}, follow=True)
        messages_followed = list(response.context["messages"])
        self.assertTrue(any("não foi possível" in str(m).lower() for m in messages_followed))
        self.assertTrue(any(m.tags == "error" for m in messages_followed))
        self.assertFalse(FormDelegation.objects.filter(visit=visit).exists())


class VisitDelegationContextDataTests(DirectoratesTestBase):
    """2026-08-24, pedido explicito do usuario: "ao delegar, a lista de
    delegar [deve] mostrar quem esta habilitado, para ao desmarcar, revogar
    o acesso" + "crie no card algum icone pequeno indicando que aquela
    visita esta delegada". VisitDelegateView.post() ja suportava revogar
    (delete+recreate a partir do que estiver marcado) - o que faltava era o
    contexto pra pre-marcar os checkboxes/mostrar o indicador. Cobre os 2
    pontos que alimentam o template: `visit.delegated_user_ids_str` (usado
    pelo JS pra marcar os checkboxes) e `visit.is_delegated` (usado pro
    icone no card)."""

    def test_visit_list_context_flags_delegated_visit(self):
        visit = self.make_visit()
        delegate = make_user(role="agente", primary_directorate=self.directorate)
        FormDelegation.objects.create(id=uuid.uuid4(), visit=visit, user_id=delegate.pk, delegated_by=make_user(role="admin").pk)
        admin = make_user(role="admin")
        self.client.force_login(admin)
        response = self.client.get(reverse("directorates:visit-list", kwargs={"pk": self.directorate.pk}))
        rendered_visit = next(v for v in response.context["visits"] if v.pk == visit.pk)
        self.assertTrue(rendered_visit.is_delegated)
        self.assertEqual(rendered_visit.delegated_user_ids_str, str(delegate.pk))
        self.assertContains(response, "Delegada")

    def test_visit_list_context_does_not_flag_non_delegated_visit(self):
        visit = self.make_visit()
        admin = make_user(role="admin")
        self.client.force_login(admin)
        response = self.client.get(reverse("directorates:visit-list", kwargs={"pk": self.directorate.pk}))
        rendered_visit = next(v for v in response.context["visits"] if v.pk == visit.pk)
        self.assertFalse(rendered_visit.is_delegated)
        self.assertEqual(rendered_visit.delegated_user_ids_str, "")

    def test_visit_list_context_lists_multiple_delegated_ids(self):
        visit = self.make_visit()
        admin = make_user(role="admin")
        first = make_user(role="agente", primary_directorate=self.directorate)
        second = make_user(role="agente", primary_directorate=self.directorate)
        FormDelegation.objects.create(id=uuid.uuid4(), visit=visit, user_id=first.pk, delegated_by=admin.pk)
        FormDelegation.objects.create(id=uuid.uuid4(), visit=visit, user_id=second.pk, delegated_by=admin.pk)
        self.client.force_login(admin)
        response = self.client.get(reverse("directorates:visit-list", kwargs={"pk": self.directorate.pk}))
        rendered_visit = next(v for v in response.context["visits"] if v.pk == visit.pk)
        ids_in_str = set(rendered_visit.delegated_user_ids_str.split(","))
        self.assertEqual(ids_in_str, {str(first.pk), str(second.pk)})

    def test_report_list_context_flags_delegated_visit(self):
        visit = self.make_visit()
        visit.status = "finalized"
        visit.save()
        delegate = make_user(role="agente", primary_directorate=self.directorate)
        admin = make_user(role="admin")
        FormDelegation.objects.create(id=uuid.uuid4(), visit=visit, user_id=delegate.pk, delegated_by=admin.pk)
        self.client.force_login(admin)
        response = self.client.get(reverse("directorates:report-list", kwargs={"pk": self.directorate.pk}))
        rendered_visit = next(v for v in response.context["visits"] if v.pk == visit.pk)
        self.assertTrue(rendered_visit.is_delegated)
        self.assertEqual(rendered_visit.delegated_user_ids_str, str(delegate.pk))

    def test_unchecking_delegated_user_revokes_access(self):
        """Comportamento ja existente (delete+recreate a partir do POST) -
        confirma que desmarcar quem estava habilitado de fato revoga."""
        visit = self.make_visit()
        admin = make_user(role="admin")
        delegate = make_user(role="agente", primary_directorate=self.directorate)
        FormDelegation.objects.create(id=uuid.uuid4(), visit=visit, user_id=delegate.pk, delegated_by=admin.pk)
        self.client.force_login(admin)
        url = reverse("directorates:visit-delegate", kwargs={"pk": visit.pk})
        response = self.client.post(url, {"user_ids": []}, follow=True)
        self.assertFalse(FormDelegation.objects.filter(visit=visit, user_id=delegate.pk).exists())
        messages_followed = list(response.context["messages"])
        self.assertTrue(any("removidas" in str(m) for m in messages_followed))


class ReportListGroupedByOscTests(DirectoratesTestBase):
    """2026-09-02, pedido explicito do usuario: "Somente para subvenção...
    ao invés de cada visita gerar um card daquela osc, o sistema deve gerar
    somente um card para cada osc individual" - Emendas e Fundos continua
    com 1 card por visita, sem mudanca. `MonitoringReportListView` agora
    agrupa visitas finalizadas por OSC (mantendo a mais recente por
    visit_date) so quando `is_subvencao_directorate(d) and not
    is_emendas_directorate(d)` - mesmo criterio de "Subvencao pura" usado
    pra distinguir das duas diretorias que `is_subvencao_directorate`
    normalmente trata como equivalentes. O botao "Instrumental" tambem some
    do card nesse caso (pedido explicito), ja que um card agora pode
    representar varias visitas - nao faria sentido linkar pra so uma."""

    def test_report_list_groups_multiple_finalized_visits_by_osc_in_subvencao(self):
        osc = self.make_osc()
        older = self.make_visit(osc=osc)
        older.status = "finalized"
        older.visit_date = date.today() - timedelta(days=10)
        older.save()
        newer = self.make_visit(osc=osc)
        newer.status = "finalized"
        newer.visit_date = date.today()
        newer.save()
        admin = make_user(role="admin")
        self.client.force_login(admin)
        # bimestre=all: as datas de teste podem cair em bimestres diferentes
        # dependendo do dia em que a suite roda - o agrupamento por OSC deve
        # ser testado independente desse filtro pre-existente.
        response = self.client.get(reverse("directorates:report-list", kwargs={"pk": self.directorate.pk}) + "?bimestre=all")
        osc_visits = [v for v in response.context["visits"] if v.osc_id == osc.pk]
        self.assertEqual(len(osc_visits), 1)
        self.assertEqual(osc_visits[0].pk, newer.pk)

    def test_report_list_ignores_draft_visits_when_picking_the_osc_card(self):
        """Uma visita em rascunho pra mesma OSC nunca virou card (o template
        ja filtrava por status finalizado/completo antes desta mudanca) - ela
        continua em `context["visits"]` sem alteracao (mesmo comportamento
        de sempre, preserva os testes que dependem disso), so nao pode virar
        um 2o card renderizado nem ser escolhida como representante no lugar
        da visita finalizada."""
        osc = self.make_osc()
        finalized = self.make_visit(osc=osc)
        finalized.status = "finalized"
        finalized.visit_date = date.today() - timedelta(days=5)
        finalized.save()
        draft = self.make_visit(osc=osc)
        draft.status = "draft"
        draft.visit_date = date.today()
        draft.save()
        admin = make_user(role="admin")
        self.client.force_login(admin)
        response = self.client.get(reverse("directorates:report-list", kwargs={"pk": self.directorate.pk}) + "?bimestre=all")
        marker = f'data-osc="{osc.name.lower()}"'.encode()
        self.assertEqual(response.content.count(marker), 1)
        self.assertIn(draft, response.context["visits"])

    def test_report_list_does_not_group_visits_by_osc_in_emendas(self):
        osc = self.make_osc(directorate=self.other_directorate)
        v1 = self.make_visit(osc=osc, directorate=self.other_directorate)
        v1.status = "finalized"
        v1.save()
        v2 = self.make_visit(osc=osc, directorate=self.other_directorate)
        v2.status = "finalized"
        v2.save()
        admin = make_user(role="admin")
        self.client.force_login(admin)
        response = self.client.get(reverse("directorates:report-list", kwargs={"pk": self.other_directorate.pk}) + "?bimestre=all")
        osc_visits = [v for v in response.context["visits"] if v.osc_id == osc.pk]
        self.assertEqual(len(osc_visits), 2)

    def test_report_list_hides_instrumental_button_in_subvencao(self):
        visit = self.make_visit()
        visit.status = "finalized"
        visit.save()
        admin = make_user(role="admin")
        self.client.force_login(admin)
        response = self.client.get(reverse("directorates:report-list", kwargs={"pk": self.directorate.pk}))
        instrumental_url = reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk})
        self.assertNotContains(response, instrumental_url)

    def test_report_list_keeps_instrumental_button_in_emendas(self):
        osc = self.make_osc(directorate=self.other_directorate)
        visit = self.make_visit(osc=osc, directorate=self.other_directorate)
        visit.status = "finalized"
        visit.save()
        admin = make_user(role="admin")
        self.client.force_login(admin)
        response = self.client.get(reverse("directorates:report-list", kwargs={"pk": self.other_directorate.pk}))
        instrumental_url = reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk})
        self.assertContains(response, instrumental_url)


class ReportRevertButtonTests(DirectoratesTestBase):
    """2026-10-05, pedido explicito do usuario: no card de "Relatorios e
    Pareceres", um botao por relatorio (Relatorio Final / Parecer
    Conclusivo), admin-only, que so aparece quando aquele relatorio
    especifico estiver finalizado - cada um reverte so o seu, sem mexer no
    outro. Antes existia um unico botao "Reverter para Rascunho" que
    revertia os dois juntos, sempre visivel pra admin mesmo que nenhum dos
    dois estivesse finalizado. O endpoint (`RevertReportView`,
    `visit-report-revert`) ja existia e ja era admin-only desde 2026-08-16;
    essa classe cobre o endpoint pela primeira vez, junto com os botoes."""

    def _login_admin(self):
        admin = make_user(role="admin")
        self.client.force_login(admin)
        return admin

    def test_revert_button_shows_only_when_relatorio_final_finalized(self):
        visit = self.make_visit()
        visit.status = "finalized"
        set_visit_report(visit, "relatorio_final", {"status": "finalized"})
        visit.save()
        self._login_admin()
        response = self.client.get(reverse("directorates:report-list", kwargs={"pk": self.directorate.pk}))
        self.assertContains(response, "Reverter Relatório Final")
        self.assertNotContains(response, "Reverter Parecer Conclusivo")

    def test_revert_button_shows_only_when_parecer_conclusivo_finalized(self):
        visit = self.make_visit()
        visit.status = "finalized"
        set_visit_report(visit, "parecer_conclusivo", {"status": "finalized"})
        visit.save()
        self._login_admin()
        response = self.client.get(reverse("directorates:report-list", kwargs={"pk": self.directorate.pk}))
        self.assertContains(response, "Reverter Parecer Conclusivo")
        self.assertNotContains(response, "Reverter Relatório Final")

    def test_no_revert_button_when_neither_finalized(self):
        visit = self.make_visit()
        visit.status = "finalized"
        visit.save()
        self._login_admin()
        response = self.client.get(reverse("directorates:report-list", kwargs={"pk": self.directorate.pk}))
        self.assertNotContains(response, "Reverter Relatório Final")
        self.assertNotContains(response, "Reverter Parecer Conclusivo")

    def test_revert_buttons_hidden_for_non_admin(self):
        visit = self.make_visit()
        visit.status = "finalized"
        set_visit_report(visit, "relatorio_final", {"status": "finalized"})
        set_visit_report(visit, "parecer_conclusivo", {"status": "finalized"})
        visit.save()
        diretor = make_user(role="diretor", primary_directorate=self.directorate)
        self.client.force_login(diretor)
        response = self.client.get(reverse("directorates:report-list", kwargs={"pk": self.directorate.pk}))
        self.assertNotContains(response, "Reverter Relatório Final")
        self.assertNotContains(response, "Reverter Parecer Conclusivo")

    def test_revert_endpoint_sets_only_that_report_back_to_draft(self):
        visit = self.make_visit()
        visit.status = "finalized"
        set_visit_report(visit, "relatorio_final", {"status": "finalized", "objetivos": "texto real"})
        set_visit_report(visit, "parecer_conclusivo", {"status": "finalized", "conclusao": "outro texto"})
        visit.save()
        self._login_admin()
        url = reverse("directorates:visit-report-revert", kwargs={"pk": visit.pk, "report_type": "relatorio_final"})
        response = self.client.post(url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["success"])
        from apps.directorates.views import get_visit_report_data
        visit = Visit.objects.select_related("osc", "directorate").get(pk=visit.pk)
        self.assertEqual(get_visit_report_data(visit, "relatorio_final")["status"], "draft")
        self.assertEqual(get_visit_report_data(visit, "relatorio_final")["objetivos"], "texto real")
        self.assertEqual(get_visit_report_data(visit, "parecer_conclusivo")["status"], "finalized")

    def test_revert_endpoint_forbidden_for_non_admin(self):
        visit = self.make_visit()
        set_visit_report(visit, "relatorio_final", {"status": "finalized"})
        visit.save()
        diretor = make_user(role="diretor", primary_directorate=self.directorate)
        self.client.force_login(diretor)
        url = reverse("directorates:visit-report-revert", kwargs={"pk": visit.pk, "report_type": "relatorio_final"})
        response = self.client.post(url)
        self.assertEqual(response.status_code, 403)
        from apps.directorates.views import get_visit_report_data
        visit = Visit.objects.select_related("osc", "directorate").get(pk=visit.pk)
        self.assertEqual(get_visit_report_data(visit, "relatorio_final")["status"], "finalized")


class VisitRevertViewTests(DirectoratesTestBase):
    """2026-08-27, bug real reportado pelo usuário: reverter o Instrumental
    de Visita voltava só `visit.status` pra rascunho, nunca
    `parecer_tecnico['status']` (Relatório de Visita) - se o Relatório de
    Visita já tinha sido finalizado antes do revert, ao finalizar o
    Instrumental de novo ele reaparecia direto como finalizado (estado
    velho preservado), em vez de voltar como rascunho e só liberar de novo
    quando o Instrumental for finalizado (regra normal, já garantida pela
    UI que esconde o Relatório de Visita enquanto visit.status != finalized)."""

    def _login_admin(self):
        admin = make_user(role="admin")
        self.client.force_login(admin)
        return admin

    def test_revert_resets_parecer_tecnico_status_to_draft(self):
        visit = self.make_visit()
        visit.status = "finalized"
        visit.parecer_tecnico = {"status": "finalized", "objeto_relatorio": "Texto já digitado"}
        visit.save()
        self._login_admin()
        response = self.client.post(reverse("directorates:visit-revert", kwargs={"pk": visit.pk}))
        self.assertEqual(response.status_code, 302)
        visit.refresh_from_db()
        self.assertEqual(visit.status, "draft")
        self.assertEqual(visit.parecer_tecnico["status"], "draft")
        # Conteúdo já digitado não pode ser apagado, só o status regride.
        self.assertEqual(visit.parecer_tecnico["objeto_relatorio"], "Texto já digitado")

    def test_revert_does_not_crash_when_parecer_tecnico_never_started(self):
        visit = self.make_visit()
        visit.status = "finalized"
        visit.save()
        self._login_admin()
        response = self.client.post(reverse("directorates:visit-revert", kwargs={"pk": visit.pk}))
        self.assertEqual(response.status_code, 302)
        visit.refresh_from_db()
        self.assertEqual(visit.status, "draft")
        self.assertFalse(visit.parecer_tecnico)

    def test_revert_still_admin_only(self):
        visit = self.make_visit()
        visit.status = "finalized"
        visit.save()
        agente = make_user(role="agente", primary_directorate=self.directorate)
        self.client.force_login(agente)
        response = self.client.post(reverse("directorates:visit-revert", kwargs={"pk": visit.pk}))
        self.assertEqual(response.status_code, 403)
        visit.refresh_from_db()
        self.assertEqual(visit.status, "finalized")


class VisitDocumentWaitingListTests(DirectoratesTestBase):
    """2026-08-27, bug real reportado pelo usuário (Emendas e Fundos, mas a
    view/template são compartilhadas com Subvenção): a quantidade de "Lista
    de Espera" aparecia no formulário enquanto a visita era rascunho, mas
    sumia do documento/PDF final depois de finalizar - o template do
    documento (visit_document.html) e o PDF (pdf_documents.py) nunca
    tinham essa linha na tabela "II. Dados de Atendimento", só o formulário
    de edição (visit_instrumental.html) mostrava."""

    def _login_admin(self):
        admin = make_user(role="admin")
        self.client.force_login(admin)
        return admin

    def _make_finalized_visit_with_waiting_list(self, lista_espera="sim", quantidade=7):
        visit = self.make_visit()
        visit.status = "finalized"
        visit.atendimento = {
            "presentes": {"manha": 10, "tarde": 8, "total": 18},
            "total_mes": 40,
            "lista_espera": lista_espera,
            "lista_espera_quantidade": quantidade,
        }
        visit.save()
        return visit

    def test_document_shows_waiting_list_quantity_when_marked_yes(self):
        visit = self._make_finalized_visit_with_waiting_list(lista_espera="sim", quantidade=7)
        self._login_admin()
        response = self.client.get(reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk}))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Lista de Espera", html)
        self.assertIn("7", html)

    def test_document_hides_waiting_list_card_when_marked_no(self):
        visit = self._make_finalized_visit_with_waiting_list(lista_espera="nao", quantidade=0)
        self._login_admin()
        response = self.client.get(reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk}))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertNotIn("Lista de Espera", html)

    def test_pdf_export_shows_waiting_list_quantity(self):
        import fitz

        visit = self._make_finalized_visit_with_waiting_list(lista_espera="sim", quantidade=12)
        self._login_admin()
        response = self.client.get(
            reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk}) + "?export=pdf"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        pdf = fitz.open(stream=response.content, filetype="pdf")
        text = "".join(page.get_text() for page in pdf)
        pdf.close()
        self.assertIn("Lista de Espera", text)
        self.assertIn("12", text)


class VisitDocumentPhotoPrintingTests(DirectoratesTestBase):
    """2026-10-14, bug real reportado pelo usuário: fotos anexadas à visita
    ("Fotos / Evidências") não apareciam no PDF do botão "Imprimir"
    (`render_visit_document_pdf`/`photo_grid`, `apps/core/pdf.py`) - pedido
    explícito do usuário pra cobrir Subvenção, Emendas e Fundos e Outros
    (a seção de fotos não é condicionada por diretoria, então um fix só
    resolve as três). Duas causas raiz encontradas e corrigidas juntas:

    1. `_load_image_reader()` só sabia resolver URLs http(s) (upload bem
       sucedido no Supabase Storage) ou prefixadas com `/media/` (Django
       servindo direto, só com DEBUG=True). Quando `upload_to_supabase()`
       cai no fallback local (`_save_file_locally()`, usado sempre que
       `SUPABASE_URL`/`SUPABASE_ANON_KEY` não estão configurados - como é o
       caso neste ambiente de dev, e muito provavelmente em produção
       também, já que o projeto migrou pra fora do Supabase), a URL salva é
       a rota `core:protected-media` (`/media-protegido/<path>/`) - nem
       http(s) nem `/media/`. `_load_image_reader` caía no ramo de arquivo
       local, mas sem tirar esse prefixo: `os.path.join(MEDIA_ROOT,
       url_absoluta)` descarta o MEDIA_ROOT (um componente absoluto sempre
       vence no os.path.join), o arquivo nunca era encontrado, e a foto
       era silenciosamente pulada (comportamento documentado da função -
       "falhas de download individuais sao ignoradas").
    2. Mesmo com o arquivo encontrado, `photo_grid()` quebrava o PDF
       inteiro com `LayoutError` ("too large") - cada foto era envolvida
       num `KeepTogether([img, caption])` usado como CÉLULA de uma
       `Table`. `KeepTogether.wrap()` devolve de propósito uma altura
       "infinita" (~16777215pt, sentinela) quando o conteúdo não cabe no
       espaço restante da página, pra forçar o doc template a decidir via
       `split()` - funciona pra flowables de topo de story (como já usado
       em `heading_with_body`/`PinnedToBottom`), mas uma `Table` não
       entende esse sentinela e toma a altura ao pé da letra. Corrigido
       trocando pra uma lista simples `[img, caption]` como célula (o
       Platypus já empilha flowables numa célula de Table nativamente,
       sem precisar de KeepTogether)."""

    def _login_admin(self):
        admin = make_user(role="admin")
        self.client.force_login(admin)
        return admin

    def _attach_local_photo(self, visit, filename="foto_teste.png", size=(600, 400)):
        import os

        from django.conf import settings
        from django.urls import reverse as _reverse
        from PIL import Image as PILImage

        rel_path = f"visitas/evidencias/{visit.pk}/{filename}"
        full_path = os.path.join(str(settings.MEDIA_ROOT), rel_path)
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        PILImage.new("RGB", size, color="red").save(full_path, format="PNG")
        self.addCleanup(lambda: os.path.exists(full_path) and os.remove(full_path))
        photo_url = _reverse("core:protected-media", kwargs={"file_path": rel_path})
        visit.documents = [{
            "name": filename,
            "type": "Foto / Evidência",
            "field": "fotos_camera",
            "url": photo_url,
            "uploaded_at": "2026-10-14T12:00:00",
        }]
        visit.save()
        return visit

    def test_locally_stored_photo_embeds_in_pdf_without_crashing(self):
        import fitz

        visit = self.make_visit()
        visit.status = "finalized"
        visit.save()
        self._attach_local_photo(visit)
        self._login_admin()
        response = self.client.get(
            reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk}) + "?export=pdf"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        pdf = fitz.open(stream=response.content, filetype="pdf")
        has_image = any(len(page.get_images()) > 0 for page in pdf)
        text = "".join(page.get_text() for page in pdf)
        pdf.close()
        self.assertTrue(has_image)
        self.assertIn("foto_teste.png", text)
        self.assertNotIn("Nenhuma foto", text)

    def test_outros_visit_also_prints_photos(self):
        import fitz

        outros = next(
            (d for d in Directorate.objects.order_by("name") if is_outros_directorate(d)), None
        )
        if not outros:
            self.skipTest("Diretoria 'Outros' não encontrada no banco de teste.")
        visit = self.make_visit(directorate=outros)
        visit.status = "finalized"
        visit.save()
        self._attach_local_photo(visit, filename="foto_outros.png")
        self._login_admin()
        response = self.client.get(
            reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk}) + "?export=pdf"
        )
        self.assertEqual(response.status_code, 200)
        pdf = fitz.open(stream=response.content, filetype="pdf")
        has_image = any(len(page.get_images()) > 0 for page in pdf)
        pdf.close()
        self.assertTrue(has_image)

    def test_multiple_photos_do_not_cause_layout_error(self):
        visit = self.make_visit()
        visit.status = "finalized"
        visit.save()
        import os

        from django.conf import settings
        from django.urls import reverse as _reverse
        from PIL import Image as PILImage

        docs = []
        paths = []
        for i in range(4):
            rel_path = f"visitas/evidencias/{visit.pk}/foto_multi_{i}.png"
            full_path = os.path.join(str(settings.MEDIA_ROOT), rel_path)
            os.makedirs(os.path.dirname(full_path), exist_ok=True)
            PILImage.new("RGB", (700, 500), color=(i * 40, 80, 160)).save(full_path, format="PNG")
            paths.append(full_path)
            docs.append({
                "name": f"foto_multi_{i}.png",
                "type": "Foto / Evidência",
                "field": "fotos_camera",
                "url": _reverse("core:protected-media", kwargs={"file_path": rel_path}),
                "uploaded_at": "2026-10-14T12:00:00",
            })
        self.addCleanup(lambda: [os.path.exists(p) and os.remove(p) for p in paths])
        visit.documents = docs
        visit.save()
        self._login_admin()
        response = self.client.get(
            reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk}) + "?export=pdf"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")

    def test_photo_with_exif_orientation_is_rotated_before_embedding(self):
        """2026-10-14, bug real reportado pelo usuário: fotos tiradas direto
        da câmera do celular apareciam de cabeça para baixo/de lado no PDF.
        Causa: o celular grava os pixels na orientação física do sensor e
        só marca a rotação correta na tag EXIF `Orientation` - navegador e
        app de fotos aplicam isso automaticamente, mas o `ImageReader`/
        `Image` do ReportLab leem os pixels crus e ignoram o EXIF. Corrigido
        reaplicando a rotação de verdade nos pixels (`ImageOps.exif_transpose`)
        em `_fix_image_orientation()` antes de entregar pro ReportLab."""
        import io
        import os

        import fitz
        from django.conf import settings
        from PIL import Image as PILImage

        visit = self.make_visit()
        visit.status = "finalized"
        visit.save()

        # Orientation=6 (comum em fotos de celular em retrato) exige rotacao
        # de 90 graus para exibir corretamente - uma imagem retrato (100x200)
        # vira paisagem (200x100) depois de corrigida.
        img = PILImage.new("RGB", (100, 200), color="green")
        exif = img.getexif()
        exif[0x0112] = 6
        rel_path = f"visitas/evidencias/{visit.pk}/foto_exif.jpg"
        full_path = os.path.join(str(settings.MEDIA_ROOT), rel_path)
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        img.save(full_path, format="JPEG", exif=exif)
        self.addCleanup(lambda: os.path.exists(full_path) and os.remove(full_path))

        visit.documents = [{
            "name": "foto_exif.jpg",
            "type": "Foto / Evidência",
            "field": "fotos_camera",
            "url": reverse("core:protected-media", kwargs={"file_path": rel_path}),
            "uploaded_at": "2026-10-14T12:00:00",
        }]
        visit.save()
        self._login_admin()
        response = self.client.get(
            reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk}) + "?export=pdf"
        )
        self.assertEqual(response.status_code, 200)
        pdf = fitz.open(stream=response.content, filetype="pdf")
        embedded_sizes = []
        for page in pdf:
            for img_info in page.get_images(full=True):
                xref = img_info[0]
                base = pdf.extract_image(xref)
                embedded = PILImage.open(io.BytesIO(base["image"]))
                embedded_sizes.append(embedded.size)
        pdf.close()
        # A logo do cabecalho tambem conta como imagem embutida - so
        # confirma que PELO MENOS uma imagem embutida saiu "deitada"
        # (largura > altura), provando que a rotacao de 90 graus do EXIF
        # foi aplicada nos pixels reais antes de entrar no PDF.
        self.assertTrue(any(w > h for w, h in embedded_sizes), embedded_sizes)


class VisitDocumentOutrosObservacoesTests(DirectoratesTestBase):
    """2026-10-14, bug real reportado pelo usuário: em "Outros", o campo
    "Observações" preenchido na seção II (Dados de Atendimento) nunca
    aparecia no documento finalizado nem no PDF (botão Imprimir) - ficava
    perdido. Causa raiz: `visit_document.html`/`pdf_documents.py` tratavam
    "Outros" com o mesmo `else`/ramo genérico herdado de antes da
    simplificação do formulário de Nova Visita (2026-07-25), que só lia
    `aplicacao_recurso`/`resultados_recursos` (rótulo errado "Aplicação do
    Recurso e Prestação de Contas") - mas o formulário real de "Outros"
    (visit_instrumental.html) só tem "Discriminação do Serviço"
    (`aplicacao_recurso`, rótulo diferente) e "Observações"
    (`observacoes_atendimento`), nunca `resultados_recursos`. De brinde,
    as seções III (Colaboradores/Recursos Humanos) e IV (Observações e
    Recomendações Técnicas) - que também nunca existem no formulário de
    "Outros" - ficaram sempre vazias no documento ("Nenhum colaborador
    registrado."/"Sem observações registradas."); agora somem pra "Outros",
    igual já sumiam pra "Emendas e Fundos"."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        directorates = list(Directorate.objects.order_by("name"))
        cls.outros = next((d for d in directorates if is_outros_directorate(d)), None)

    def setUp(self):
        if not self.outros:
            self.skipTest("Diretoria 'Outros' não encontrada no banco de teste.")

    def _login_admin(self):
        admin = make_user(role="admin")
        self.client.force_login(admin)
        return admin

    def _make_finalized_outros_visit(self):
        visit = self.make_visit(directorate=self.outros)
        visit.status = "finalized"
        visit.atendimento = {
            "aplicacao_recurso": "Texto da discriminação do serviço prestado",
            "observacoes_atendimento": "Texto das observações da equipe técnica",
        }
        visit.save()
        return visit

    def test_document_shows_discriminacao_and_observacoes_with_correct_labels(self):
        visit = self._make_finalized_outros_visit()
        self._login_admin()
        response = self.client.get(reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk}))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Discriminação do Serviço", html)
        self.assertIn("Texto da discriminação do serviço prestado", html)
        self.assertIn("Texto das observações da equipe técnica", html)
        self.assertNotIn("Aplicação do Recurso e Prestação de Contas", html)

    def test_document_hides_empty_colaboradores_and_observacoes_tecnicas_sections(self):
        visit = self._make_finalized_outros_visit()
        self._login_admin()
        response = self.client.get(reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk}))
        html = response.content.decode()
        self.assertNotIn("Recursos Humanos", html)
        self.assertNotIn("Observações e Recomendações Técnicas", html)

    def test_pdf_shows_discriminacao_and_observacoes(self):
        import fitz

        visit = self._make_finalized_outros_visit()
        self._login_admin()
        response = self.client.get(
            reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk}) + "?export=pdf"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        pdf = fitz.open(stream=response.content, filetype="pdf")
        text = "".join(page.get_text() for page in pdf)
        pdf.close()
        self.assertIn("Discriminação do Serviço", text)
        self.assertIn("Texto da discriminação do serviço prestado", text)
        self.assertIn("Texto das observações da equipe técnica", text)
        self.assertNotIn("Aplicação do Recurso e Prestação de Contas", text)


class VisitCardRegisteredByDirectorateTests(DirectoratesTestBase):
    """2026-08-27, pedido explícito do usuário: nos cards de visita de
    Subvenção/Emendas e Fundos, mostrar de qual diretoria é o perfil de
    quem registrou aquela visita - "isso vai servir só para controle de
    quem é administrador" (admin-only, não aparece pra diretor/agente)."""

    def _login_admin(self):
        admin = make_user(role="admin")
        self.client.force_login(admin)
        return admin

    def test_admin_sees_creator_directorate_on_visit_list_card(self):
        other_directorate = self.other_directorate
        owner = make_user(role="agente", primary_directorate=other_directorate)
        visit = self.make_visit(user=owner)
        self._login_admin()
        response = self.client.get(reverse("directorates:visit-list", kwargs={"pk": self.directorate.pk}))
        rendered_visit = next(v for v in response.context["visits"] if v.pk == visit.pk)
        self.assertEqual(rendered_visit.registered_by_directorate, other_directorate.name)
        self.assertContains(response, other_directorate.name)

    def test_admin_sees_sem_diretoria_when_creator_has_no_primary_directorate(self):
        owner = make_user(role="agente", primary_directorate=None)
        visit = self.make_visit(user=owner)
        self._login_admin()
        response = self.client.get(reverse("directorates:visit-list", kwargs={"pk": self.directorate.pk}))
        rendered_visit = next(v for v in response.context["visits"] if v.pk == visit.pk)
        self.assertIsNone(rendered_visit.registered_by_directorate)
        self.assertContains(response, "Sem diretoria")

    def test_admin_sees_admin_label_when_creator_is_admin_role(self):
        """2026-09-01, pedido explícito do usuário: quem criou a visita
        sendo admin mostra "Admin" no lugar da diretoria (ou de "Sem
        diretoria", que era o caso mais comum pra conta admin, já que
        normalmente não tem primary_directorate nenhuma)."""
        creator_admin = make_user(role="admin")
        visit = self.make_visit(user=creator_admin)
        self._login_admin()
        response = self.client.get(reverse("directorates:visit-list", kwargs={"pk": self.directorate.pk}))
        rendered_visit = next(v for v in response.context["visits"] if v.pk == visit.pk)
        self.assertEqual(rendered_visit.registered_by_directorate, "Admin")
        self.assertContains(response, "Admin")

    def test_admin_sees_admin_label_when_creator_is_superuser_without_admin_role(self):
        """Mesma definição de "admin" já usada em get_admin_user_ids():
        is_superuser conta mesmo que profile.role não seja "admin"."""
        creator_superuser = make_user(role="user", is_superuser=True)
        visit = self.make_visit(user=creator_superuser)
        self._login_admin()
        response = self.client.get(reverse("directorates:visit-list", kwargs={"pk": self.directorate.pk}))
        rendered_visit = next(v for v in response.context["visits"] if v.pk == visit.pk)
        self.assertEqual(rendered_visit.registered_by_directorate, "Admin")

    def test_non_admin_does_not_see_directorate_pill(self):
        """Checa o VALOR renderizado (nome da diretoria), não a classe CSS -
        `.registered-by-directorate-pill` aparece sempre no <style> da
        página, independente de is_admin_user, então checar a classe CSS
        crua dava falso positivo."""
        owner = make_user(role="agente", primary_directorate=self.other_directorate)
        self.make_visit(user=owner)
        diretor = make_user(role="diretor", primary_directorate=self.directorate)
        self.client.force_login(diretor)
        response = self.client.get(reverse("directorates:visit-list", kwargs={"pk": self.directorate.pk}))
        self.assertNotIn(self.other_directorate.name, response.content.decode())
        self.assertFalse(response.context["is_admin_user"])

    def test_admin_sees_creator_directorate_on_monitoramento_dashboard(self):
        owner = make_user(role="agente", primary_directorate=self.other_directorate)
        visit = self.make_visit(user=owner)
        self._login_admin()
        response = self.client.get(
            reverse("monitoramento:home", kwargs={"pk": self.directorate.pk}) + "?tab=visits"
        )
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn(self.other_directorate.name, html)


class VisitDirectorateFilterSelectTests(DirectoratesTestBase):
    """2026-09-01, pedido explícito do usuário: um selectbox com todas as
    diretorias nas páginas de Instrumental de Visita (Subvenção/Emendas e
    Fundos), admin-only, pra filtrar os cards pela mesma "diretoria de quem
    registrou" já exibida (entrada anterior de 2026-08-27). Filtro é 100%
    client-side (JS lê `data-registered-directorate` de cada `.visit-card`)
    - os testes aqui cobrem o que o Django efetivamente controla: o select
    renderiza (ou não) e o atributo de dado só vaza no HTML pra quem tem
    permissão de ver a informação."""

    def _login_admin(self):
        admin = make_user(role="admin")
        self.client.force_login(admin)
        return admin

    def test_admin_sees_directorate_select_with_all_directorates(self):
        self._login_admin()
        response = self.client.get(reverse("directorates:visit-list", kwargs={"pk": self.directorate.pk}))
        html = response.content.decode()
        self.assertIn('id="registered-directorate-filter"', html)
        self.assertIn(self.directorate.name, html)
        self.assertIn(self.other_directorate.name, html)
        self.assertIn('<option value="Admin">Admin</option>', html)
        self.assertIn('<option value="Sem diretoria">Sem diretoria</option>', html)

    def test_non_admin_does_not_see_directorate_select(self):
        diretor = make_user(role="diretor", primary_directorate=self.directorate)
        self.client.force_login(diretor)
        response = self.client.get(reverse("directorates:visit-list", kwargs={"pk": self.directorate.pk}))
        self.assertNotIn('id="registered-directorate-filter"', response.content.decode())

    def test_card_carries_registered_directorate_data_attribute_for_admin(self):
        owner = make_user(role="agente", primary_directorate=self.other_directorate)
        self.make_visit(user=owner)
        self._login_admin()
        response = self.client.get(reverse("directorates:visit-list", kwargs={"pk": self.directorate.pk}))
        self.assertIn(f'data-registered-directorate="{self.other_directorate.name}"', response.content.decode())

    def test_card_does_not_carry_data_attribute_for_non_admin(self):
        """A pill visual já era escondida pra não-admin; o atributo data-*
        cru no HTML precisa sumir também, senão vaza no dev tools/view
        source mesmo sem a pill aparecer na tela."""
        owner = make_user(role="agente", primary_directorate=self.other_directorate)
        self.make_visit(user=owner)
        diretor = make_user(role="diretor", primary_directorate=self.directorate)
        self.client.force_login(diretor)
        response = self.client.get(reverse("directorates:visit-list", kwargs={"pk": self.directorate.pk}))
        self.assertNotIn("data-registered-directorate", response.content.decode())

    def test_admin_sees_directorate_select_on_monitoramento_dashboard(self):
        self._login_admin()
        response = self.client.get(
            reverse("monitoramento:home", kwargs={"pk": self.directorate.pk}) + "?tab=visits"
        )
        html = response.content.decode()
        self.assertIn('id="inline-registered-directorate-filter"', html)


@override_settings(STORAGES=STATIC_TEST_STORAGES)
class DirectorateDetailViewRedirectTests(TestCase):
    """DirectorateDetailView.get() nunca renderiza a própria página: sempre
    redireciona para o módulo específico com base no nome (sem acento) da
    diretoria. Esse roteamento não foi alterado neste diff, mas é o fluxo
    "home via dir_slug" mais importante do app."""

    def _get_as_admin(self, directorate):
        admin = make_user(role="admin")
        self.client.force_login(admin)
        return self.client.get(reverse("directorates:detail", kwargs={"pk": directorate.pk}))

    def test_cras_directorate_redirects_to_cras_home(self):
        directorate = Directorate.objects.filter(name__iexact="CRAS").first()
        if not directorate:
            self.skipTest("Diretoria 'CRAS' não encontrada no banco de teste.")
        response = self._get_as_admin(directorate)
        self.assertRedirects(
            response,
            reverse("cras:home", kwargs={"pk": directorate.pk}),
            fetch_redirect_response=False,
        )

    def test_monitoring_directorate_redirects_to_monitoramento_home(self):
        directorate = Directorate.objects.filter(name__iexact="Outros").first()
        if not directorate:
            self.skipTest("Diretoria 'Outros' não encontrada no banco de teste.")
        response = self._get_as_admin(directorate)
        self.assertRedirects(
            response,
            reverse("monitoramento:home", kwargs={"pk": directorate.pk}),
            fetch_redirect_response=False,
        )


class WorkPlanObjectivesAndVisitLinkTests(DirectoratesTestBase):
    """Feature 2026-07 (Emendas e Fundos): os textos 'Objeto do Relatório' e
    item 2 A/B/C do relatório de visita passam a viver no plano de trabalho
    (WorkPlanObjectivesView), a visita guarda o plano vinculado
    (visits.work_plan_id) — auto-selecionado quando a OSC tem um único plano —
    e o VisitReportView herda os textos do plano com fallback para a OSC."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.emendas = Directorate.objects.filter(name__icontains="emenda").first()

    def setUp(self):
        if not self.emendas:
            self.skipTest("Diretoria 'Emendas e Fundos' não encontrada no banco de teste.")

    def _login_admin(self):
        admin = make_user(role="admin")
        self.client.force_login(admin)
        return admin

    def _create_visit_via_post(self, osc, extra=None):
        url = reverse("directorates:visit-create", kwargs={"pk": osc.directorate.pk})
        payload = {
            "osc": str(osc.pk),
            "status": "draft",
            "identificacao[visit_date_1]": date.today().isoformat(),
        }
        payload.update(extra or {})
        response = self.client.post(url, payload)
        self.assertEqual(response.status_code, 302)
        return Visit.objects.filter(osc=osc).latest("created_at")

    def test_plan_objectives_post_saves_the_four_fields(self):
        osc = self.make_osc(directorate=self.emendas)
        plan = self.make_work_plan(osc=osc, directorate=self.emendas)
        self._login_admin()
        url = reverse("directorates:plan-objectives", kwargs={"pk": plan.pk})
        response = self.client.post(
            url,
            {
                "objeto": "Objeto do relatório do plano",
                "objetivos": "Texto dos objetivos",
                "metas": "Texto das metas",
                "atividades": "Texto das atividades",
            },
        )
        self.assertEqual(response.status_code, 302)
        plan.refresh_from_db()
        self.assertEqual(plan.objeto, "Objeto do relatório do plano")
        self.assertEqual(plan.objetivos, "Texto dos objetivos")
        self.assertEqual(plan.metas, "Texto das metas")
        self.assertEqual(plan.atividades, "Texto das atividades")

    def test_plan_objectives_denied_for_user_without_directorate_access(self):
        osc = self.make_osc(directorate=self.emendas)
        plan = self.make_work_plan(osc=osc, directorate=self.emendas)
        outsider_directorate = Directorate.objects.exclude(pk=self.emendas.pk).order_by("name").first()
        outsider = make_user(role="agente", primary_directorate=outsider_directorate)
        self.client.force_login(outsider)
        url = reverse("directorates:plan-objectives", kwargs={"pk": plan.pk})
        response = self.client.post(url, {"objeto": "hack"}, follow=False)
        self.assertRedirects(response, reverse("core:landing"), fetch_redirect_response=False)
        plan.refresh_from_db()
        self.assertEqual(plan.objeto, "")

    def test_visit_create_auto_links_single_work_plan(self):
        osc = self.make_osc(directorate=self.emendas)
        plan = self.make_work_plan(osc=osc, directorate=self.emendas)
        self._login_admin()
        visit = self._create_visit_via_post(osc)
        self.assertEqual(visit.work_plan_id, plan.pk)

    def test_visit_create_uses_chosen_plan_when_osc_has_multiple(self):
        osc = self.make_osc(directorate=self.emendas)
        self.make_work_plan(osc=osc, directorate=self.emendas)
        plan_b = self.make_work_plan(osc=osc, directorate=self.emendas)
        self._login_admin()
        visit = self._create_visit_via_post(osc, {"work_plan": str(plan_b.pk)})
        self.assertEqual(visit.work_plan_id, plan_b.pk)

    def test_visit_create_with_multiple_plans_and_no_choice_links_none(self):
        osc = self.make_osc(directorate=self.emendas)
        self.make_work_plan(osc=osc, directorate=self.emendas)
        self.make_work_plan(osc=osc, directorate=self.emendas)
        self._login_admin()
        visit = self._create_visit_via_post(osc)
        self.assertIsNone(visit.work_plan_id)

    def test_visit_create_ignores_plan_belonging_to_another_osc(self):
        osc = self.make_osc(directorate=self.emendas)
        self.make_work_plan(osc=osc, directorate=self.emendas)
        self.make_work_plan(osc=osc, directorate=self.emendas)
        other_osc = self.make_osc(name="Outra OSC", directorate=self.emendas)
        foreign_plan = self.make_work_plan(osc=other_osc, directorate=self.emendas)
        self._login_admin()
        visit = self._create_visit_via_post(osc, {"work_plan": str(foreign_plan.pk)})
        self.assertIsNone(visit.work_plan_id)

    def test_visit_create_outside_emendas_links_no_plan(self):
        non_emendas = (
            Directorate.objects.exclude(name__icontains="emenda")
            .exclude(name__icontains="fundo")
            .filter(name__iexact="Outros")
            .first()
        )
        if not non_emendas:
            self.skipTest("Diretoria 'Outros' não encontrada no banco de teste.")
        osc = self.make_osc(directorate=non_emendas)
        self.make_work_plan(osc=osc, directorate=non_emendas)
        self._login_admin()
        visit = self._create_visit_via_post(osc)
        self.assertIsNone(visit.work_plan_id)

    def test_report_inherits_texts_from_linked_plan(self):
        osc = self.make_osc(directorate=self.emendas)
        osc.objeto = "Objeto da OSC"
        osc.objetivos = "Objetivos da OSC"
        osc.save()
        plan = self.make_work_plan(osc=osc, directorate=self.emendas)
        plan.objeto = "Objeto do plano"
        plan.objetivos = "Objetivos do plano"
        plan.metas = "Metas do plano"
        plan.atividades = "Atividades do plano"
        plan.save()
        visit = self.make_visit(osc=osc, directorate=self.emendas)
        visit.work_plan = plan
        visit.save()
        self._login_admin()
        url = reverse(
            "directorates:visit-report",
            kwargs={"pk": visit.pk, "report_type": "parecer_tecnico"},
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        report_data = response.context["report_data"]
        self.assertEqual(report_data["objeto_relatorio"], "Objeto do plano")
        self.assertEqual(report_data["item2_a_objetivos"], "Objetivos do plano")
        self.assertEqual(report_data["item2_b_metas"], "Metas do plano")
        self.assertEqual(report_data["item2_c_atividades"], "Atividades do plano")

    def test_report_falls_back_to_osc_text_when_plan_field_is_empty(self):
        osc = self.make_osc(directorate=self.emendas)
        osc.objeto = "Objeto da OSC"
        osc.save()
        plan = self.make_work_plan(osc=osc, directorate=self.emendas)
        plan.objetivos = "Objetivos do plano"
        plan.save()
        visit = self.make_visit(osc=osc, directorate=self.emendas)
        visit.work_plan = plan
        visit.save()
        self._login_admin()
        url = reverse(
            "directorates:visit-report",
            kwargs={"pk": visit.pk, "report_type": "parecer_tecnico"},
        )
        response = self.client.get(url)
        report_data = response.context["report_data"]
        self.assertEqual(report_data["objeto_relatorio"], "Objeto da OSC")
        self.assertEqual(report_data["item2_a_objetivos"], "Objetivos do plano")

    def test_report_without_linked_plan_keeps_using_osc_texts(self):
        osc = self.make_osc(directorate=self.emendas)
        osc.objeto = "Objeto da OSC"
        osc.save()
        visit = self.make_visit(osc=osc, directorate=self.emendas)
        self._login_admin()
        url = reverse(
            "directorates:visit-report",
            kwargs={"pk": visit.pk, "report_type": "parecer_tecnico"},
        )
        response = self.client.get(url)
        report_data = response.context["report_data"]
        self.assertEqual(report_data["objeto_relatorio"], "Objeto da OSC")


class RelatorioFinalItem4EmendasTests(DirectoratesTestBase):
    """2026-09-23, pedido explícito do usuário, só em Emendas e Fundos: o
    item 4 do Relatório Final perde o sub-item "c) Das atividades" (vira
    a/b/c/d, com "Dos resultados"/"Da execução financeira" reletrados), e o
    PDF passa a mostrar a data (local_data/homologacao_local_data) abaixo do
    item 5 e abaixo da Homologação. Subvenção não muda em nada."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        directorates = list(Directorate.objects.order_by("name"))
        cls.emendas = next((d for d in directorates if is_emendas_directorate(d)), None)
        cls.subvencao = next(
            (d for d in directorates if is_subvencao_directorate(d) and not is_emendas_directorate(d)),
            None,
        )

    def setUp(self):
        if not self.emendas or not self.subvencao:
            self.skipTest("Diretorias 'Emendas e Fundos'/'Subvenção' não encontradas no banco de teste.")

    def _login_admin(self):
        admin = make_user(role="admin")
        self.client.force_login(admin)
        return admin

    def _make_visit_with_report(self, directorate):
        visit = self.make_visit(directorate=directorate)
        report = {
            "osc_name": visit.osc.name,
            "objetivos": "Texto dos objetivos",
            "metas": "Texto das metas",
            "atividades": "Texto das atividades",
            "resultados": "Texto dos resultados",
            "execucao_financeira": "Texto da execução financeira",
            "cumprimento_objeto_final": "Texto do cumprimento do objeto",
            "texto_homologacao": "Texto da homologação",
            "local_data": "Uberlândia, 17 de agosto de 2026",
            "homologacao_local_data": "Uberlândia, 18 de agosto de 2026",
            "status": "draft",
        }
        set_visit_report(visit, "relatorio_final", report)
        return visit

    def _report_url(self, visit):
        return reverse(
            "directorates:visit-report",
            kwargs={"pk": visit.pk, "report_type": "relatorio_final"},
        )

    def test_emendas_form_drops_atividades_and_relabels(self):
        visit = self._make_visit_with_report(self.emendas)
        self._login_admin()
        response = self.client.get(self._report_url(visit))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertNotIn("Das atividades", html)
        self.assertIn("c) Dos resultados", html)
        self.assertIn("d) Da execução financeira", html)

    def test_subvencao_form_keeps_atividades_untouched(self):
        visit = self._make_visit_with_report(self.subvencao)
        self._login_admin()
        response = self.client.get(self._report_url(visit))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("c) Das atividades", html)
        self.assertIn("d) Dos resultados", html)
        self.assertIn("e) Da execução financeira", html)

    def test_emendas_pdf_drops_atividades_and_shows_dates(self):
        import fitz

        visit = self._make_visit_with_report(self.emendas)
        self._login_admin()
        response = self.client.get(self._report_url(visit) + "?export=pdf")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        pdf = fitz.open(stream=response.content, filetype="pdf")
        text = "".join(page.get_text() for page in pdf)
        pdf.close()
        self.assertNotIn("Das atividades", text)
        self.assertNotIn("Texto das atividades", text)
        self.assertIn("c) Dos resultados", text)
        self.assertIn("d) Da execução financeira", text)
        self.assertIn("Uberlândia, 17 de agosto de 2026", text)
        self.assertIn("Uberlândia, 18 de agosto de 2026", text)

    def test_subvencao_pdf_keeps_atividades_and_has_no_date(self):
        import fitz

        visit = self._make_visit_with_report(self.subvencao)
        self._login_admin()
        response = self.client.get(self._report_url(visit) + "?export=pdf")
        self.assertEqual(response.status_code, 200)
        pdf = fitz.open(stream=response.content, filetype="pdf")
        text = "".join(page.get_text() for page in pdf)
        pdf.close()
        self.assertIn("Das atividades", text)
        self.assertIn("Texto das atividades", text)
        self.assertIn("d) Dos resultados", text)
        self.assertIn("e) Da execução financeira", text)
        self.assertNotIn("Uberlândia, 17 de agosto de 2026", text)
        self.assertNotIn("Uberlândia, 18 de agosto de 2026", text)

    def test_emendas_backfills_missing_dates_on_preexisting_report_data(self):
        """Bug real reportado pelo usuário (2026-09-23): uma visita cujo
        relatorio_final já existe no banco (ainda que com um schema antigo/
        incompleto, ex. só chaves de PSE herdadas de outro tipo de
        relatório) cai no ramo "else" de VisitReportView.get_context_data(),
        que só faz backfill de `osc_name` - `local_data`/
        `homologacao_local_data` ficavam None pra sempre nesse caso, então a
        data nunca aparecia no formulário nem no PDF, mesmo em Emendas."""
        visit = self.make_visit(directorate=self.emendas)
        visit.relatorio_final = {"item5_enabled": False}
        visit.save()
        self._login_admin()
        response = self.client.get(self._report_url(visit))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('id="local_data" value="Uberlândia,', html)
        self.assertIn('id="homologacao_local_data" value="Uberlândia,', html)


class PartnershipTableOscRowTests(DirectoratesTestBase):
    """2026-10-05, pedido explícito do usuário: na tabela "Dados da
    Parceria" do PDF (botão Imprimir/Visualizar) do Relatório Final e do
    Parecer Conclusivo, adicionar uma linha "OSC" com o nome da OSC, acima
    da linha "CNPJ" - o nome só aparecia no cabeçalho do documento, nunca
    na própria tabela. Vale pras duas diretorias (Subvenção/Emendas e
    Fundos) e pros dois tipos de relatório - `_partnership_data_table()`
    (apps/directorates/pdf_documents.py) é compartilhada pelos dois, então
    uma mudança só resolve os 4 casos. Só o PDF - o formulário web
    (report_form.html) já mostrava "OSC parceira" como campo próprio, fora
    da tabela, não mexido."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        directorates = list(Directorate.objects.order_by("name"))
        cls.emendas = next((d for d in directorates if is_emendas_directorate(d)), None)
        cls.subvencao = next(
            (d for d in directorates if is_subvencao_directorate(d) and not is_emendas_directorate(d)),
            None,
        )

    def setUp(self):
        if not self.emendas or not self.subvencao:
            self.skipTest("Diretorias 'Emendas e Fundos'/'Subvenção' não encontradas no banco de teste.")

    def _login_admin(self):
        admin = make_user(role="admin")
        self.client.force_login(admin)
        return admin

    def _assert_osc_row_above_cnpj(self, directorate, report_type):
        import fitz

        osc = self.make_osc(name=f"OSC Teste PDF {uuid.uuid4().hex[:8]}", directorate=directorate)
        visit = self.make_visit(osc=osc, directorate=directorate)
        visit.status = "finalized"
        setattr(visit, report_type, {"osc_name": osc.name, "cnpj": "12.345.678/0001-99", "status": "draft"})
        visit.save()
        self._login_admin()
        url = reverse(
            "directorates:visit-report",
            kwargs={"pk": visit.pk, "report_type": report_type},
        )
        response = self.client.get(url + "?export=pdf")
        self.assertEqual(response.status_code, 200)
        pdf = fitz.open(stream=response.content, filetype="pdf")
        text = "".join(page.get_text() for page in pdf)
        pdf.close()
        self.assertIn(osc.name, text)
        self.assertLess(text.find("OSC"), text.find("CNPJ"))

    def test_relatorio_final_subvencao(self):
        self._assert_osc_row_above_cnpj(self.subvencao, "relatorio_final")

    def test_relatorio_final_emendas(self):
        self._assert_osc_row_above_cnpj(self.emendas, "relatorio_final")

    def test_parecer_conclusivo_subvencao(self):
        self._assert_osc_row_above_cnpj(self.subvencao, "parecer_conclusivo")

    def test_parecer_conclusivo_emendas(self):
        self._assert_osc_row_above_cnpj(self.emendas, "parecer_conclusivo")


class WorkPlanDescriptionSubvencaoTests(DirectoratesTestBase):
    """"Descrição do plano" (2026-08-24, pedido explícito do usuário,
    inicialmente "Somente em Subvenção"): mesmo recurso que Emendas e Fundos
    já tinha (WorkPlanObjectivesView salvando objeto/objetivos/metas/
    atividades no plano, herdados pelo Relatório de Visita) - so que sem UI
    nenhuma pra Subvenção preencher esses 4 campos. `self.directorate` (a
    com mais OSCs no banco de dev real) já é confirmada "Subvenção" alhures
    nesta suíte - usada diretamente aqui, com skip se isso mudar."""

    def setUp(self):
        if not is_subvencao_directorate(self.directorate) or is_emendas_directorate(self.directorate):
            self.skipTest("A diretoria com mais OSCs no banco de teste não é mais Subvenção (sem ser Emendas).")

    def _login_admin(self):
        admin = make_user(role="admin")
        self.client.force_login(admin)
        return admin

    def test_plan_list_shows_description_button_for_subvencao_plan(self):
        """WorkPlanObjectivesView é reaproveitada sem mudança nenhuma - só a
        UI (ícone/modal) é nova pra Subvenção."""
        osc = self.make_osc()
        plan = self.make_work_plan(osc=osc)
        self._login_admin()
        response = self.client.get(reverse("directorates:plan-list", kwargs={"pk": self.directorate.pk}))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Descrição do plano", html)
        self.assertIn("Descrição do plano de trabalho", html)
        self.assertIn(f"openWorkPlanDescription(this)", html)
        self.assertIn(reverse("directorates:plan-objectives", kwargs={"pk": plan.pk}), html)

    def test_plan_objectives_post_saves_the_four_fields_for_subvencao(self):
        osc = self.make_osc()
        plan = self.make_work_plan(osc=osc)
        self._login_admin()
        url = reverse("directorates:plan-objectives", kwargs={"pk": plan.pk})
        response = self.client.post(
            url,
            {
                "objeto": "Objeto do plano Subvenção",
                "objetivos": "Objetivos do plano Subvenção",
                "metas": "Metas do plano Subvenção",
                "atividades": "Atividades do plano Subvenção",
            },
        )
        self.assertEqual(response.status_code, 302)
        plan.refresh_from_db()
        self.assertEqual(plan.objeto, "Objeto do plano Subvenção")
        self.assertEqual(plan.objetivos, "Objetivos do plano Subvenção")
        self.assertEqual(plan.metas, "Metas do plano Subvenção")
        self.assertEqual(plan.atividades, "Atividades do plano Subvenção")

    def test_visita_relatorio_herda_os_4_campos_do_plano_da_osc(self):
        """Fluxo completo pedido pelo usuário: preencher a "Descrição do
        plano" e ver os mesmos 4 textos pré-preenchidos no Relatório de
        Visita (parecer_tecnico) de uma visita daquela OSC."""
        osc = self.make_osc()
        osc.objeto = "Objeto da OSC (nao deveria aparecer)"
        osc.save()
        plan = self.make_work_plan(osc=osc)
        plan.objeto = "Objeto do plano de trabalho"
        plan.objetivos = "Objetivos do plano de trabalho"
        plan.metas = "Metas estabelecidas do plano"
        plan.atividades = "Atividades do plano"
        plan.save()
        visit = self.make_visit(osc=osc)
        visit.work_plan = plan
        visit.save()
        self._login_admin()
        url = reverse(
            "directorates:visit-report",
            kwargs={"pk": visit.pk, "report_type": "parecer_tecnico"},
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        report_data = response.context["report_data"]
        self.assertEqual(report_data["objeto_relatorio"], "Objeto do plano de trabalho")
        self.assertEqual(report_data["item2_a_objetivos"], "Objetivos do plano de trabalho")
        self.assertEqual(report_data["item2_b_metas"], "Metas estabelecidas do plano")
        self.assertEqual(report_data["item2_c_atividades"], "Atividades do plano")

    def test_description_button_also_present_for_emendas_plan(self):
        """Usuário testou o botão que Emendas já tinha ("Objeto e descrição
        dos objetivos") e reportou que ele não abria nada em produção - não
        foi possível reproduzir a causa raiz com dados de teste simples
        (o modal antigo abria normalmente num plano novo/vazio), então em
        vez de depurar um bug não-reproduzível, o pedido virou "implementar
        esse campo em Emendas e Fundos também" com o MESMO modal novo,
        substituindo o antigo por completo (plan_objectives_modal.html foi
        removido do projeto)."""
        emendas = Directorate.objects.filter(name__icontains="emenda").first()
        if not emendas:
            self.skipTest("Diretoria 'Emendas e Fundos' não encontrada no banco de teste.")
        osc = self.make_osc(directorate=emendas)
        plan = self.make_work_plan(osc=osc, directorate=emendas)
        self._login_admin()
        response = self.client.get(reverse("directorates:plan-list", kwargs={"pk": emendas.pk}))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Descrição do plano", html)
        self.assertIn("Descrição do plano de trabalho", html)
        self.assertIn("openWorkPlanDescription(this)", html)
        self.assertIn(reverse("directorates:plan-objectives", kwargs={"pk": plan.pk}), html)
        self.assertNotIn("openPlanObjectives", html)
        self.assertNotIn("Objeto e descrição dos objetivos", html)

    def test_visita_relatorio_herda_os_4_campos_do_plano_para_emendas(self):
        """Mesmo fluxo completo do teste de Subvenção acima, mas pra Emendas
        e Fundos - confirma que unificar o modal não quebrou a herança já
        existente (WorkPlanObjectivesView/get_visit_report_texts nunca
        tiveram branch por diretoria, só a UI que disparava foi trocada)."""
        emendas = Directorate.objects.filter(name__icontains="emenda").first()
        if not emendas:
            self.skipTest("Diretoria 'Emendas e Fundos' não encontrada no banco de teste.")
        osc = self.make_osc(directorate=emendas)
        plan = self.make_work_plan(osc=osc, directorate=emendas)
        plan.objeto = "Objeto do plano Emendas"
        plan.objetivos = "Objetivos do plano Emendas"
        plan.metas = "Metas do plano Emendas"
        plan.atividades = "Atividades do plano Emendas"
        plan.save()
        visit = self.make_visit(osc=osc, directorate=emendas)
        visit.work_plan = plan
        visit.save()
        self._login_admin()
        url = reverse(
            "directorates:visit-report",
            kwargs={"pk": visit.pk, "report_type": "parecer_tecnico"},
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        report_data = response.context["report_data"]
        self.assertEqual(report_data["objeto_relatorio"], "Objeto do plano Emendas")
        self.assertEqual(report_data["item2_a_objetivos"], "Objetivos do plano Emendas")
        self.assertEqual(report_data["item2_b_metas"], "Metas do plano Emendas")
        self.assertEqual(report_data["item2_c_atividades"], "Atividades do plano Emendas")


@override_settings(STORAGES=STATIC_TEST_STORAGES)
class DirectorateListViewTests(TestCase):
    def test_anonymous_user_redirected_to_login(self):
        response = self.client.get(reverse("directorates:list"))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith(reverse("accounts:login")))

    def test_admin_sees_all_directorates(self):
        admin = make_user(role="admin")
        self.client.force_login(admin)
        response = self.client.get(reverse("directorates:list"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            list(response.context["directorates"]), list(Directorate.objects.order_by("name"))
        )

    def test_regular_user_sees_only_linked_directorates(self):
        directorate = Directorate.objects.first()
        user = make_user(role="user", primary_directorate=directorate)
        self.client.force_login(user)
        response = self.client.get(reverse("directorates:list"))
        self.assertEqual(response.status_code, 200)
        seen = list(response.context["directorates"])
        self.assertEqual(seen, [directorate])


class FinalizedDateFooterTests(DirectoratesTestBase):
    """2026-11-30, pedido explícito do usuário (Subvenção e Emendas e Fundos):
    - Instrumental de Visita: rodapé "Uberlândia - MG, <data>" do documento
      finalizado passa a ser a data da FINALIZAÇÃO (não mais a Data da Visita),
      imutável depois de finalizado.
    - Relatório de Visita (parecer_tecnico): some "Data de Preenchimento";
      rodapé "Uberlândia - MG, <data>" só depois de finalizado, com a data da
      finalização.
    - Só Subvenção: "B) Das metas estabelecidas" vira um campo único."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        directorates = list(Directorate.objects.order_by("name"))
        cls.emendas = next((d for d in directorates if is_emendas_directorate(d)), None)
        cls.subvencao = next(
            (d for d in directorates if is_subvencao_directorate(d) and not is_emendas_directorate(d)),
            None,
        )

    def setUp(self):
        if not self.emendas or not self.subvencao:
            self.skipTest("Diretorias 'Emendas e Fundos'/'Subvenção' não encontradas no banco de teste.")
        self.admin = make_user(role="admin")
        self.client.force_login(self.admin)

    def _instrumental_url(self, visit):
        return reverse("directorates:visit-instrumental", kwargs={"pk": visit.pk})

    def _report_url(self, visit):
        return reverse("directorates:visit-report", kwargs={"pk": visit.pk, "report_type": "parecer_tecnico"})

    def _post_report(self, visit, data):
        import json
        return self.client.post(self._report_url(visit), {"data": json.dumps(data)})

    def test_instrumental_finalize_stamps_date_and_keeps_it(self):
        from apps.directorates.views import format_uberlandia_date
        visit = self.make_visit(directorate=self.emendas)
        visit.visit_date = date(2026, 1, 5)
        visit.save()

        self.client.post(self._instrumental_url(visit), {"status": "draft"})
        visit.refresh_from_db()
        self.assertNotIn("finalized_at", visit.identificacao or {})

        self.client.post(self._instrumental_url(visit), {"status": "finalized"})
        visit.refresh_from_db()
        stamp = visit.identificacao.get("finalized_at")
        self.assertTrue(stamp)

        # Re-POST num visita ja finalizada nao troca a data
        self.client.post(self._instrumental_url(visit), {"status": "finalized", "identificacao[finalized_at]": "2020-01-01T00:00:00+00:00"})
        visit.refresh_from_db()
        self.assertEqual(visit.identificacao["finalized_at"], stamp)

        html = self.client.get(self._instrumental_url(visit)).content.decode()
        self.assertIn(format_uberlandia_date(visit.finalized_at), html)
        self.assertNotIn("Uberlândia - MG, 05 de", html)

    def test_instrumental_pdf_shows_finalization_date(self):
        import fitz
        from apps.directorates.views import format_uberlandia_date
        visit = self.make_visit(directorate=self.subvencao)
        self.client.post(self._instrumental_url(visit), {"status": "finalized"})
        visit.refresh_from_db()
        response = self.client.get(self._instrumental_url(visit) + "?export=pdf")
        self.assertEqual(response.status_code, 200)
        pdf = fitz.open(stream=response.content, filetype="pdf")
        text = "".join(page.get_text() for page in pdf)
        pdf.close()
        self.assertIn(format_uberlandia_date(visit.finalized_at), text)

    def test_revert_clears_finalization_dates(self):
        visit = self.make_visit(directorate=self.emendas)
        visit.status = "finalized"
        visit.identificacao = {"finalized_at": "2026-01-01T12:00:00+00:00"}
        visit.parecer_tecnico = {"status": "finalized", "finalized_at": "2026-01-02T12:00:00+00:00"}
        visit.save()
        self.client.post(reverse("directorates:visit-revert", kwargs={"pk": visit.pk}))
        visit.refresh_from_db()
        self.assertNotIn("finalized_at", visit.identificacao)
        self.assertNotIn("finalized_at", visit.parecer_tecnico)

    def test_report_hides_fill_date_and_shows_footer_only_when_finalized(self):
        from apps.directorates.views import format_uberlandia_date
        for directorate in (self.subvencao, self.emendas):
            visit = self.make_visit(directorate=directorate)
            visit.status = "finalized"
            visit.save()

            self._post_report(visit, {"status": "draft", "finalized_at": "2020-01-01T00:00:00+00:00"})
            visit.refresh_from_db()
            self.assertNotIn("finalized_at", visit.parecer_tecnico)
            html = self.client.get(self._report_url(visit)).content.decode()
            self.assertNotIn("Data de Preenchimento", html)
            self.assertNotIn("Uberlândia - MG,", html)

            self._post_report(visit, {"status": "finalized"})
            visit.refresh_from_db()
            stamp = visit.parecer_tecnico["finalized_at"]
            self._post_report(visit, {"status": "finalized"})
            visit.refresh_from_db()
            self.assertEqual(visit.parecer_tecnico["finalized_at"], stamp)

            label = format_uberlandia_date(visit.parecer_tecnico_finalized_at)
            html = self.client.get(self._report_url(visit)).content.decode()
            self.assertIn(label, html)
            self.assertNotIn("Data de Preenchimento", html)

    def test_subvencao_metas_single_field_merges_legacy_quant(self):
        visit = self.make_visit(directorate=self.subvencao)
        visit.status = "finalized"
        visit.parecer_tecnico = {"status": "draft", "item2_b_metas": "Meta qual", "item2_b_metas_quant": "Meta quant"}
        visit.save()
        html = self.client.get(self._report_url(visit)).content.decode()
        self.assertNotIn('id="pt-item2-metas-quant"', html)
        self.assertIn("Meta qual\n\nMeta quant", html)

    def test_emendas_metas_keeps_two_fields(self):
        visit = self.make_visit(directorate=self.emendas)
        visit.status = "finalized"
        visit.parecer_tecnico = {"status": "draft", "item2_b_metas": "Meta qual", "item2_b_metas_quant": "Meta quant"}
        visit.save()
        html = self.client.get(self._report_url(visit)).content.decode()
        self.assertIn('id="pt-item2-metas-quant"', html)

    def test_subvencao_metas_prefilled_from_osc(self):
        visit = self.make_visit(directorate=self.subvencao)
        visit.osc.metas = "Meta herdada da OSC"
        visit.osc.save()
        visit.status = "finalized"
        visit.save()
        html = self.client.get(self._report_url(visit)).content.decode()
        self.assertIn("Meta herdada da OSC", html)
        self.assertEqual(html.count('id="pt-item2-metas-qual"'), 1)


class OscLevelFinalReportsTests(DirectoratesTestBase):
    """2026-12-04 - bug real em produção: em Subvenção o card de "Relatórios
    e Pareceres" é 1 por OSC (visita finalizada mais recente), mas o Relatório
    Final/Parecer Conclusivo ficavam salvos por visita - finalizar uma visita
    nova da OSC "escondia" o relatório feito na anterior. Agora, em Subvenção,
    os dois são da OSC (Osc.relatorio_final/parecer_conclusivo). Emendas e
    Fundos continua 1 por visita."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        directorates = list(Directorate.objects.order_by("name"))
        cls.emendas = next((d for d in directorates if is_emendas_directorate(d)), None)
        cls.subvencao = next(
            (d for d in directorates if is_subvencao_directorate(d) and not is_emendas_directorate(d)),
            None,
        )

    def setUp(self):
        if not self.emendas or not self.subvencao:
            self.skipTest("Diretorias 'Emendas e Fundos'/'Subvenção' não encontradas no banco de teste.")
        self.admin = make_user(role="admin")
        self.client.force_login(self.admin)

    def _finalized_visit(self, directorate, osc, days_ago):
        visit = self.make_visit(osc=osc, directorate=directorate)
        visit.visit_date = date.today() - timedelta(days=days_ago)
        visit.status = "finalized"
        visit.save()
        return visit

    def _report_url(self, visit, report_type):
        return reverse("directorates:visit-report", kwargs={"pk": visit.pk, "report_type": report_type})

    def _save(self, visit, report_type, data):
        import json
        return self.client.post(self._report_url(visit, report_type), {"data": json.dumps(data)})

    def test_subvencao_final_report_survives_newer_visit_of_same_osc(self):
        osc = self.make_osc(directorate=self.subvencao)
        older = self._finalized_visit(self.subvencao, osc, days_ago=10)
        self._save(older, "relatorio_final", {"status": "finalized", "resultados": "Texto da Helen"})

        newer = self._finalized_visit(self.subvencao, osc, days_ago=1)

        osc.refresh_from_db()
        self.assertEqual(osc.relatorio_final["resultados"], "Texto da Helen")
        older.refresh_from_db()
        self.assertFalse(older.relatorio_final)

        html = self.client.get(self._report_url(newer, "relatorio_final")).content.decode()
        self.assertIn("Texto da Helen", html)

        response = self.client.get(
            reverse("directorates:report-list", kwargs={"pk": self.subvencao.pk}) + "?bimestre=all"
        )
        cards = [v for v in response.context["visits"] if v.osc_id == osc.pk]
        self.assertEqual([v.pk for v in cards], [newer.pk])
        self.assertEqual(cards[0].rf_status, "finalized")

    def test_subvencao_parecer_conclusivo_is_per_osc_and_prefills_from_osc_final_report(self):
        osc = self.make_osc(directorate=self.subvencao)
        first = self._finalized_visit(self.subvencao, osc, days_ago=5)
        second = self._finalized_visit(self.subvencao, osc, days_ago=1)
        self._save(first, "relatorio_final", {"status": "draft", "cnpj": "11.222.333/0001-44"})

        response = self.client.get(self._report_url(second, "parecer_conclusivo"))
        self.assertEqual(response.context["report_data"]["cnpj"], "11.222.333/0001-44")

        self._save(second, "parecer_conclusivo", {"status": "draft", "conclusao": "Parecer da OSC"})
        response = self.client.get(self._report_url(first, "parecer_conclusivo"))
        self.assertEqual(response.context["report_data"]["conclusao"], "Parecer da OSC")

    def test_subvencao_revert_resets_osc_report(self):
        osc = self.make_osc(directorate=self.subvencao)
        visit = self._finalized_visit(self.subvencao, osc, days_ago=1)
        self._save(visit, "relatorio_final", {"status": "finalized", "resultados": "X"})

        url = reverse("directorates:visit-report-revert", kwargs={"pk": visit.pk, "report_type": "relatorio_final"})
        self.assertEqual(self.client.post(url).status_code, 200)
        osc.refresh_from_db()
        self.assertEqual(osc.relatorio_final["status"], "draft")
        self.assertEqual(osc.relatorio_final["resultados"], "X")

    def test_subvencao_saving_osc_report_never_touches_legacy_visit_data(self):
        osc = self.make_osc(directorate=self.subvencao)
        visit = self._finalized_visit(self.subvencao, osc, days_ago=1)
        visit.relatorio_final = {"status": "finalized", "resultados": "Dado antigo"}
        visit.save()

        self._save(visit, "relatorio_final", {"status": "draft", "resultados": "Novo"})
        visit.refresh_from_db()
        self.assertEqual(visit.relatorio_final, {"status": "finalized", "resultados": "Dado antigo"})

    def test_emendas_keeps_final_report_per_visit(self):
        osc = self.make_osc(directorate=self.emendas)
        older = self._finalized_visit(self.emendas, osc, days_ago=10)
        newer = self._finalized_visit(self.emendas, osc, days_ago=1)
        self._save(older, "relatorio_final", {"status": "finalized", "resultados": "Só da visita antiga"})

        older.refresh_from_db()
        osc.refresh_from_db()
        self.assertEqual(older.relatorio_final["resultados"], "Só da visita antiga")
        self.assertIsNone(osc.relatorio_final)
        response = self.client.get(self._report_url(newer, "relatorio_final"))
        self.assertNotEqual(response.context["report_data"].get("resultados"), "Só da visita antiga")
