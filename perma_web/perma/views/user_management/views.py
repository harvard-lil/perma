import logging
from abc import ABC, abstractmethod
from typing import NotRequired, TypedDict

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import REDIRECT_FIELD_NAME, login as auth_login
from django.contrib.auth import views as auth_views
from django.contrib.auth.forms import AuthenticationForm, PasswordResetForm
from django.forms import Form
from django.core.exceptions import PermissionDenied
from django.db.models import Count, F, IntegerField, Max, OuterRef, Prefetch, Q, Subquery, Sum
from django.db.models.functions import Coalesce, Greatest
from django.db.models.query import QuerySet
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseForbidden,
    HttpResponseRedirect,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, render
from django.template.context_processors import csrf
from django.urls import reverse, reverse_lazy
from django.utils.decorators import method_decorator
from django.utils.html import format_html
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.generic import UpdateView
from django_ratelimit.decorators import ratelimit

from perma.email import (
    get_activation_email_context,
    send_staff_invited_new_user_email,
    send_user_email,
)
from perma.forms import (
    OrganizationForm,
    OrganizationWithRegistrarForm,
    RegistrarForm,
    UserAddAdminForm,
    UserAddOrganizationForm,
    UserAddRegistrarForm,
    UserAddSponsoringRegistrarForm,
    UserForm,
    UserFormWithAdmin,
    UserFormWithOrganization,
    MultipleUsersFormWithOrganization,
    UserFormWithRegistrar,
    UserFormWithSponsoringRegistrar,
)
from perma.models import (
    Folder,
    Link,
    LinkUser,
    Organization,
    Registrar,
    Sponsorship,
    UserOrganizationAffiliation,
)
from perma.views.user_management.access import (
    allow_staff,
    allow_registrar,
    allow_organization_user,
    allow_staff_or_registrar,
    allow_staff_registrar_or_org_user,
)
from perma.utils import (
    apply_pagination,
    apply_search_query,
    apply_sort_order,
    export_queryset,
    get_form_data,
    parse_int_or_400,
    ratelimit_ip_key,
    remove_control_characters,
    user_passes_test_or_403,
)
from perma.views.user_management.render import add_user_management_ui, render_user_management
from perma.views.common import valid_member_sorts, valid_org_sorts, valid_registrar_sorts
from perma.views.user_sign_up import email_new_user
from perma.celery_tasks.user_management import send_user_email_from_bulk_addition
from waffle import flag_is_active

logger = logging.getLogger(__name__)


### HELPERS ###

class RequireOrgOrRegOrAdminUser:
    """ Mixin for class-based views that requires user to be an org user, registrar user, or admin. """
    @method_decorator(user_passes_test_or_403(allow_staff_registrar_or_org_user))
    def dispatch(self, request, *args, **kwargs):
        return super(RequireOrgOrRegOrAdminUser, self).dispatch(request, *args, **kwargs)

class RequireRegOrAdminUser:
    """ Mixin for class-based views that requires user to be a registrar user or admin. """
    @method_decorator(user_passes_test_or_403(allow_staff_or_registrar))
    def dispatch(self, request, *args, **kwargs):
        return super(RequireRegOrAdminUser, self).dispatch(request, *args, **kwargs)

class RequireAdminUser:
    """ Mixin for class-based views that requires user to be an admin. """
    @method_decorator(user_passes_test_or_403(allow_staff))
    def dispatch(self, request, *args, **kwargs):
        return super(RequireAdminUser, self).dispatch(request, *args, **kwargs)


@user_passes_test_or_403(allow_staff)
def manage_registrar(request):
    """
    Perma admins can manage registrars (libraries)
    """

    # handle creation of new registrars
    form = RegistrarForm(get_form_data(request), prefix = "a")
    if request.method == 'POST':
        if form.is_valid():
            new_registrar = form.save(commit=False)
            new_registrar.status = "approved"
            new_registrar.save()

            return HttpResponseRedirect(reverse('user_management_manage_registrar'))

    registrars = Registrar.objects.all()

    # handle annotations
    registrars = registrars.annotate(
        registrar_users=Count('users', distinct=True),
        last_active_registrar=Max('users__last_login'),
        last_active_org_user=Max('organizations__users__last_login')
    ).annotate(
        # Greatest on MySQL returns NULL if any fields are NULL:
        # use of Coalesce here is a workaround
        # https://docs.djangoproject.com/en/2.0/ref/models/database-functions/
        last_active=Greatest(Coalesce('last_active_registrar', 'last_active_org_user'), 'last_active_org_user')
    )

    # handle sorting
    registrars, sort = apply_sort_order(request, registrars, valid_registrar_sorts, nulls_as_lowest=('last_active',))
    if sort.endswith('link_count'):
        total_link_count = F('link_count') + F('sponsored_link_count')
        registrars = registrars.order_by(total_link_count.desc() if sort.startswith('-') else total_link_count.asc(), 'pk')

    # handle search
    registrars, search_query = apply_search_query(request, registrars, ['name', 'email', 'website'])

    # handle status filter
    status = request.GET.get('status', '')
    if status:
        registrars = registrars.filter(status=status)

    orgs_count = Organization.objects.filter(registrar__in=registrars).count()
    links_count = Registrar.objects.filter(pk__in=registrars.order_by().values('pk')).aggregate(count=Sum(F('link_count') + F('sponsored_link_count'), default=0))['count']

    # handle pagination
    registrars = apply_pagination(request, registrars)

    return render_user_management(request, 'user_management/manage_registrars.html', {
        'registrars': registrars,
        'orgs_count': orgs_count,
        'links_count': links_count,
        'this_page': 'users_registrars',
        'search_query': search_query,
        'status': status,
        'sort': sort,
        'form': form,
    })



@user_passes_test_or_403(allow_staff_or_registrar)
def manage_single_registrar(request, registrar_id):
    """ Edit details for a registrar. """

    target_registrar = get_object_or_404(Registrar, id=registrar_id)
    if not request.user.can_edit_registrar(target_registrar):
        return HttpResponseForbidden()

    form = RegistrarForm(get_form_data(request), prefix = "a", instance=target_registrar)
    if request.method == 'POST':
        if form.is_valid():
            form.save()
            if request.user.is_staff:
                return HttpResponseRedirect(reverse('user_management_manage_registrar'))
            else:
                return HttpResponseRedirect(reverse('settings_affiliations'))

    return render_user_management(request, 'user_management/manage_single_registrar.html', {
        'target_registrar': target_registrar,
        'this_page': 'users_registrars',
        'form': form
    })


@user_passes_test_or_403(allow_staff_registrar_or_org_user)
def manage_organization(request):
    """
    Admin and registrar users can manage organizations (journals)
    """

    is_admin = request.user.is_staff
    if is_admin:
        form = OrganizationWithRegistrarForm(get_form_data(request), prefix = "a")
    else:
        form = OrganizationForm(get_form_data(request), prefix = "a")

    if request.method == 'POST':
        if form.is_valid():
            new_org = form.save(commit=False)
            if not is_admin:
                new_org.registrar_id = request.user.registrar_id
            new_org.save()
            return HttpResponseRedirect(reverse('user_management_manage_organization'))

    orgs = Organization.objects.accessible_to(request.user).select_related('registrar')

    # add annotations
    orgs = orgs.annotate(
        organization_users=Count('users', distinct=True),
        last_active=Max('users__last_login'),
    )

    # handle sorting
    orgs, sort = apply_sort_order(request, orgs, valid_org_sorts, nulls_as_lowest=('last_active',))

    # handle search
    orgs, search_query = apply_search_query(request, orgs, ['name', 'registrar__name'])

    # handle registrar filter
    registrar_filter = request.GET.get('registrar', '')
    if registrar_filter:
        registrar_filter = parse_int_or_400(registrar_filter)
        orgs = orgs.filter(registrar__id=registrar_filter)
        registrar_filter = get_object_or_404(Registrar, pk=registrar_filter)

    # get total user count (count each person once, even if they belong to more than one org)
    users_count = LinkUser.objects.filter(organizations__in=orgs.order_by().values('pk')).distinct().count()

    links_count = Organization.objects.filter(pk__in=orgs.order_by().values('pk')).aggregate(count=Sum('link_count', default=0))['count']

    # handle pagination
    orgs = apply_pagination(request, orgs)

    return render_user_management(request, 'user_management/manage_orgs.html', {
        'orgs': orgs,
        'this_page': 'users_orgs',
        'search_query': search_query,
        'users_count': users_count,
        'links_count': links_count,
        'registrars': Registrar.objects.all().order_by('name'),
        'registrar_filter': registrar_filter,
        'sort': sort,
        'form': form,
    }, screen='manage_orgs')


@user_passes_test_or_403(allow_staff_registrar_or_org_user)
def manage_single_organization(request, org_id):
    """ Edit organization details. """
    target_org = get_object_or_404(Organization, id=org_id)
    if not request.user.can_edit_organization(target_org):
        return HttpResponseForbidden()

    if request.user.is_staff:
        form = OrganizationWithRegistrarForm(get_form_data(request), prefix = "a", instance=target_org)
    else:
        form = OrganizationForm(get_form_data(request), prefix = "a", instance=target_org)

    if request.method == 'POST':
        if form.is_valid():
            form.save()
            return HttpResponseRedirect(reverse('user_management_manage_organization'))

    return render_user_management(request, 'user_management/manage_single_organization.html', {
        'target_org': target_org,
        'this_page': 'users_orgs',
        'form': form,
    })


@user_passes_test_or_403(allow_staff_registrar_or_org_user)
def manage_single_organization_delete(request, org_id):
    """
        Delete an empty org
    """
    target_org = get_object_or_404(Organization, id=org_id)
    if not request.user.can_edit_organization(target_org):
        return HttpResponseForbidden()

    if request.method == 'POST':
        if target_org.links.count() > 0:
            return HttpResponseForbidden()

        target_org.safe_delete()
        target_org.save()

        return HttpResponseRedirect(reverse('user_management_manage_organization'))

    return render_user_management(request, 'user_management/organization_delete_confirm.html', {
        'target_org': target_org,
        'this_page': 'users_orgs',
    })


@user_passes_test_or_403(allow_staff)
def manage_admin_user(request):
    return list_users_in_group(request, 'admin_user')

@user_passes_test_or_403(allow_staff)
def manage_single_admin_user_delete(request, user_id):
    return delete_user_in_group(request, user_id, 'admin_user')

@user_passes_test_or_403(allow_staff_or_registrar)
def manage_registrar_user(request):
    return list_users_in_group(request, 'registrar_user')

@user_passes_test_or_403(allow_staff)
def manage_single_registrar_user(request, user_id):
    return edit_user_in_group(request, user_id, 'registrar_user')

@user_passes_test_or_403(allow_staff)
def manage_single_registrar_user_delete(request, user_id):
    return delete_user_in_group(request, user_id, 'registrar_user')

@user_passes_test_or_403(allow_staff)
def manage_single_registrar_user_reactivate(request, user_id):
    return reactive_user_in_group(request, user_id, 'registrar_user')

@user_passes_test_or_403(allow_staff_or_registrar)
def manage_sponsored_user(request):
    return list_sponsored_users(request)


@user_passes_test_or_403(allow_staff_or_registrar)
def manage_sponsored_user_export_user_list(request: HttpRequest) -> HttpResponse | JsonResponse:
    # Get query results via list_sponsored_users
    field_names = [
        'email',
        'first_name',
        'last_name',
        'date_joined',
        'last_login',
        'sponsoring_registrar',
        'sponsorship_status',
        'sponsorship_created_at',
        'sponsorship_expires_at'
    ]
    records = list_sponsored_users(request, export=True)
    users = records.annotate(
        sponsoring_registrar=F('sponsorships__registrar__name'),
        sponsorship_status=F('sponsorships__status'),
        sponsorship_created_at=F('sponsorships__created_at'),
        sponsorship_expires_at=F('sponsorships__expires_at'),
    ).values(*field_names).order_by(*records.query.order_by, 'sponsorships__registrar_id')
    filename = 'perma-sponsored-users'

    # Export records in appropriate format based on `format` URL parameter
    export_format = request.GET.get('format', '').casefold()
    if export_format not in ['csv', 'json']:
        export_format = 'csv'
    response = export_queryset(users, export_format, field_names, filename)
    return response


@user_passes_test_or_403(allow_staff_or_registrar)
def manage_single_sponsored_user(request, user_id):
    return edit_user_in_group(request, user_id, 'sponsored_user')

@user_passes_test_or_403(allow_staff)
def manage_single_sponsored_user_delete(request, user_id):
    return delete_user_in_group(request, user_id, 'sponsored_user')

@user_passes_test_or_403(allow_staff)
def manage_single_sponsored_user_reactivate(request, user_id):
    return reactive_user_in_group(request, user_id, 'sponsored_user')

@user_passes_test_or_403(allow_staff)
def manage_user(request):
    return list_users_in_group(request, 'user')

@user_passes_test_or_403(allow_staff)
def manage_single_user(request, user_id):
    return edit_user_in_group(request, user_id, 'user')

@user_passes_test_or_403(allow_staff)
def manage_single_user_delete(request, user_id):
    return delete_user_in_group(request, user_id, 'user')

@user_passes_test_or_403(allow_staff)
def manage_single_user_reactivate(request, user_id):
    return reactive_user_in_group(request, user_id, 'user')

@user_passes_test_or_403(allow_staff_registrar_or_org_user)
def manage_organization_user(request):
    return list_users_in_group(request, 'organization_user')


@user_passes_test_or_403(allow_staff_registrar_or_org_user)
def manage_organization_user_export_user_list(request: HttpRequest):
    """Return a file listing users across organizations."""
    # Use the same authorized affiliations as the user list.
    field_names = [
        'email',
        'first_name',
        'last_name',
        'date_joined',
        'last_login',
        'organization_name',
        'affiliation_expires_at',
    ]
    records = list_users_in_group(request, 'organization_user', export=True)
    org_users = records.annotate(
        organization_name=F('visible_organization_name'),
        affiliation_expires_at=F('visible_affiliation_expires_at'),
    ).values(*field_names).order_by(*records.query.order_by, 'visible_organization_id')
    filename = 'perma-organization-users'

    # Export records in appropriate format based on `format` URL parameter
    export_format = request.GET.get('format', '').casefold()
    if export_format not in ['csv', 'json']:
        export_format = 'csv'
    response = export_queryset(org_users, export_format, field_names, filename)
    return response


@user_passes_test_or_403(allow_staff_registrar_or_org_user)
def manage_single_organization_user(request, user_id):
    return edit_user_in_group(request, user_id, 'organization_user')

@user_passes_test_or_403(allow_staff)
def manage_single_organization_user_delete(request, user_id):
    return delete_user_in_group(request, user_id, 'organization_user')

@user_passes_test_or_403(allow_staff)
def manage_single_organization_user_reactivate(request, user_id):
    return reactive_user_in_group(request, user_id, 'organization_user')


@user_passes_test_or_403(allow_staff_registrar_or_org_user)
def manage_single_organization_export_user_list(
    request: HttpRequest, org_id: int
) -> HttpResponse | JsonResponse:
    """Return a file listing all users belonging to an organization."""
    target_org = get_object_or_404(Organization, id=org_id)
    if not request.user.can_edit_organization(target_org):
        return HttpResponseForbidden()

    # Generate output records from query results and add organization name
    field_names = [
        'email',
        'first_name',
        'last_name',
        'date_joined',
        'last_login',
        'organization_name',
    ]
    org_users = (
        LinkUser.objects.filter(organizations__id=org_id)
        .annotate(organization_name=F('organizations__name'))
        .values(*field_names)
    )
    filename = f'perma-organization-{org_id}-users'

    # Export records in appropriate format based on `format` URL parameter
    export_format = request.GET.get('format', '').casefold()
    if export_format not in ['csv', 'json']:
        export_format = 'csv'
    response = export_queryset(org_users, export_format, field_names, filename)
    return response


def links_created_in_orgs_count(orgs):
    """ Count links each user created in the requested organizations. """
    links_count = (
        Link.objects.filter(created_by=OuterRef('pk'), organization__in=orgs)
        .order_by()
        .values('created_by')
        .annotate(count=Count('*'))
        .values('count')
    )
    return Coalesce(Subquery(links_count, output_field=IntegerField()), 0)


@user_passes_test_or_403(allow_staff_registrar_or_org_user)
def list_users_in_group(request: HttpRequest, group_name: str, export: bool = False):
    """
        Show list of users with given group name.
    """

    users = LinkUser.objects.distinct().prefetch_related('organizations')
    search_fields = ['email', 'first_name', 'last_name', 'organizations__name']
    if group_name == 'organization_user':
        # Scope the association itself: separate M2M filters can match different
        # organizations, including a historical membership in a deleted one.
        visible_orgs = Organization.objects.all()
        if not request.user.is_staff:
            if request.user.is_registrar_user():
                visible_orgs = visible_orgs.filter(registrar_id=request.user.registrar_id)
            else:
                visible_orgs = visible_orgs.filter(pk__in=request.user.organizations.all())
        org_filter = request.GET.get('org', '')
        if org_filter:
            org_filter = parse_int_or_400(org_filter)
            visible_orgs = visible_orgs.filter(pk=org_filter)
        registrar_filter = request.GET.get('registrar', '')
        if registrar_filter:
            registrar_filter = parse_int_or_400(registrar_filter)
            visible_orgs = visible_orgs.filter(registrar_id=registrar_filter)
        users = users.filter(userorganizationaffiliation__organization__in=visible_orgs).alias(
            # Bind search/export fields to this join before later filters can
            # introduce another reverse-relation join.
            visible_organization_name=F('userorganizationaffiliation__organization__name'),
            visible_affiliation_expires_at=F('userorganizationaffiliation__expires_at'),
            visible_organization_id=F('userorganizationaffiliation__organization_id'),
        ).prefetch_related(None).prefetch_related(Prefetch('organizations', queryset=visible_orgs, to_attr='visible_organizations'))
        search_fields[-1] = 'visible_organization_name'

    # handle sorting
    users, sort = apply_sort_order(request, users, valid_member_sorts, nulls_as_lowest=('last_login',))

    # handle search
    users, search_query = apply_search_query(request, users, search_fields)

    registrar_filter = request.GET.get('registrar', '')
    if registrar_filter:
        registrar_filter = parse_int_or_400(registrar_filter)

    registrars = None
    orgs = None

    # apply permissions limits
    if request.user.is_staff:
        if registrar_filter:
            orgs = Organization.objects.filter(registrar__id=registrar_filter).order_by('name')
        else:
            orgs = Organization.objects.all().order_by('name')
        registrars = Registrar.objects.filter(status__in=['pending', 'approved']).order_by('name')
    elif request.user.is_registrar_user():
        if group_name == 'organization_user':
            orgs = Organization.objects.filter(registrar_id=request.user.registrar_id).order_by('name')
        elif group_name == 'sponsored_user':
            users = users.filter(sponsoring_registrars=request.user.registrar)
        else:
            users = users.filter(registrar=request.user.registrar)
    elif request.user.is_organization_user and group_name != 'organization_user':
        users = users.filter(organizations__in=request.user.organizations.all())

    # apply group filter
    if group_name == 'admin_user':
        users = users.exclude(is_staff=False)
    elif group_name == 'registrar_user':
        users = users.exclude(registrar_id=None).prefetch_related('registrar')
    elif group_name == 'sponsored_user':
        users = users.exclude(sponsoring_registrars=None).prefetch_related('sponsoring_registrars', 'sponsorships')
    elif group_name != 'organization_user':
        # careful handling to include users associated only with deleted orgs
        users = users.filter(registrar_id=None, is_staff=False).exclude(organizations__user_deleted=0).filter(sponsorships=None)

    # handle status filter
    status = request.GET.get('status', '')
    if status:
        if status == 'active':
            users = users.filter(is_confirmed=True, is_active=True)
        elif status == 'deactivated':
            users = users.filter(is_confirmed=True, is_active=False)
        elif status == 'unactivated':
            users = users.filter(is_confirmed=False, is_active=False)

    # handle upgrade filter
    upgrade = request.GET.get('upgrade', '')
    if upgrade:
        users = users.filter(requested_account_type=upgrade)

    # handle org filter
    org_filter = request.GET.get('org', '')
    if org_filter:
        org_filter = parse_int_or_400(org_filter)
        if group_name == 'organization_user':
            org_filter = get_object_or_404(visible_orgs, pk=org_filter)
        else:
            users = users.filter(organizations__id=org_filter)
            org_filter = get_object_or_404(Organization, pk=org_filter)

    # handle registrar filter
    if registrar_filter:
        if group_name == 'sponsored_user':
            users = users.filter(sponsoring_registrars__id=registrar_filter)
        elif group_name == 'registrar_user':
            users = users.filter(registrar_id=registrar_filter)
        if group_name == 'organization_user' and not request.user.is_staff:
            if request.user.is_registrar_user():
                permitted_registrars = Registrar.objects.filter(pk=request.user.registrar_id)
            else:
                permitted_registrars = Registrar.objects.filter(organizations__in=request.user.organizations.all())
            registrar_filter = get_object_or_404(permitted_registrars.distinct(), pk=registrar_filter)
        else:
            registrar_filter = get_object_or_404(Registrar, pk=registrar_filter)

    # handle sponsorship status filter:
    sponsorship_status = request.GET.get('sponsorship_status', '')
    if sponsorship_status:
        users = users.filter(sponsorships__status=sponsorship_status)

    # if exporting records (e.g. for CSV or JSON output), return query manager directly
    if export is True:
        return users

    # get total counts in a single query
    totals = users.aggregate(
        total=Count('pk'),
        active=Count('pk', filter=Q(is_active=True, is_confirmed=True)),
        deactivated=Count('pk', filter=Q(is_confirmed=True, is_active=False)),
        links=Sum('link_count', default=0),
    )
    total_users = totals['total']
    active_users = totals['active']
    deactivated_users = totals['deactivated']
    # work-around for https://github.com/harvard-lil/perma/issues/3276: use math to get the number
    # of unactivated users instead of running the expensive SQL query generated by the ORM
    unactivated_users = total_users - active_users - deactivated_users

    if group_name == 'organization_user':
        total_created_links_count = Link.objects.filter(organization__in=visible_orgs, created_by__in=users.order_by().values('pk')).count()
        if sort.endswith('link_count'):
            visible_link_count = links_created_in_orgs_count(visible_orgs)
            users = users.order_by(visible_link_count.desc() if sort.startswith('-') else visible_link_count.asc(), 'pk')
    else:
        total_created_links_count = totals['links']

    # handle pagination
    users = apply_pagination(request, users, count=total_users)

    if group_name == 'organization_user':
        user_ids = [user.pk for user in users]

        link_counts = dict(
            Link.objects.filter(organization__in=visible_orgs, created_by__in=user_ids)
            .order_by()
            .values('created_by')
            .annotate(count=Count('*'))
            .values_list('created_by', 'count')
        )

        for user in users:
            user.visible_link_count = link_counts.get(user.pk, 0)

    # Searching for an org name lists its members, but their link counts still include all orgs the viewer can see. 
    # If the search matches an org, suggest the org filter, which will limit the counts to that org.
    search_matches_org = False
    if group_name == 'organization_user' and search_query and not org_filter and visible_orgs.count() > 1:
        matching_orgs = visible_orgs

        for word in search_query.split():
            matching_orgs = matching_orgs.filter(name__icontains=word)

        search_matches_org = matching_orgs.exists()

    context = {
        'this_page': f'users_{group_name}s',
        'users': users,
        'active_users': active_users,
        'deactivated_users': deactivated_users if request.user.is_staff else None,  # only expose to staff, for unknown historical reasons
        'unactivated_users': unactivated_users,
        'orgs': orgs,
        'total_created_links_count': total_created_links_count,
        'registrars': registrars,
        'group_name': group_name,
        'pretty_group_name': group_name.replace('_', ' ').capitalize(),
        'user_list_url': f'user_management_manage_{group_name}',
        'reactivate_user_url': f'user_management_manage_single_{group_name}_reactivate',
        'single_user_url': f'user_management_manage_single_{group_name}',
        'delete_user_url': f'user_management_manage_single_{group_name}_delete',
        'add_user_url': f'user_management_{group_name}_add_user',
        'add_multiple_users_url': f'user_management_{group_name}_add_multiple_users',
        'sort': sort,
        'search_query': search_query,
        'search_matches_org': search_matches_org,
        'registrar_filter': registrar_filter,
        'org_filter': org_filter,
        'status': status,
        'upgrade': upgrade,
        'sponsorship_status': sponsorship_status
    }
    context['pretty_group_name_plural'] = context['pretty_group_name'] + "s"
    context['bulk_org_user_creation_feature_flag'] = flag_is_active(request, 'bulk-organization-user-creation')

    return render_user_management(request, 'user_management/manage_users.html', context, group_name=group_name)


@user_passes_test_or_403(allow_staff_or_registrar)
def list_sponsored_users(
    request: HttpRequest, group_name: str = 'sponsored_user', export: bool = False
) -> HttpResponse | QuerySet[LinkUser]:
    """
    Show list of sponsored users. Adapted from `list_users_in_group` for improved performance.

    If `export` is enabled, returns a query manager for exporting user records.
    """
    from perma.models import Sponsorship

    registrars = None
    registrar_filter = request.GET.get('registrar', '')
    if request.user.is_registrar_user():
        sponsorships = Sponsorship.objects.filter(registrar=request.user.registrar)
    else:
        sponsorships = Sponsorship.objects.all()
        registrars = Registrar.objects.exclude(sponsorships=None).order_by('name')

        # handle registrar filter
        if registrar_filter:
            registrar_filter = parse_int_or_400(registrar_filter)
            sponsorships = sponsorships.filter(registrar_id=registrar_filter)
            registrar_filter = get_object_or_404(Registrar, pk=registrar_filter)

    # handle sponsorship status filter:
    sponsorship_status = request.GET.get('sponsorship_status', '')
    if sponsorship_status:
        sponsorships = sponsorships.filter(status=sponsorship_status)

    sponsorship_ids = sponsorships.values_list('id', flat=True)
    users = LinkUser.objects.distinct().filter(sponsorships__in=sponsorship_ids).prefetch_related('sponsorships', 'sponsorships__registrar')

    # handle user status filter
    status = request.GET.get('status', '')
    if status:
        if status == 'active':
            users = users.filter(is_confirmed=True, is_active=True)
        elif status == 'deactivated':
            users = users.filter(is_confirmed=True, is_active=False)
        elif status == 'unactivated':
            users = users.filter(is_confirmed=False, is_active=False)

    # handle sorting
    users, sort = apply_sort_order(request, users, valid_member_sorts, nulls_as_lowest=('last_login',))

    # handle search
    users, search_query = apply_search_query(request, users, ['email', 'first_name', 'last_name'])

    # if exporting records (e.g. for CSV or JSON output), return query manager directly
    if export is True:
        return users

    # get total counts
    active_users = users.filter(is_active=True, is_confirmed=True).count()
    deactivated_users = users.filter(is_confirmed=True, is_active=False).count()
    total_users = users.count()
    unactivated_users = total_users - active_users - deactivated_users

    sponsored_links = Link.objects.filter(created_by__in=users.order_by().values('pk'))
    if request.user.is_registrar_user():
        sponsored_links = sponsored_links.filter(folders__sponsored_by=request.user.registrar)
    elif registrar_filter:
        sponsored_links = sponsored_links.filter(folders__sponsored_by=registrar_filter)
    else:
        sponsored_links = sponsored_links.filter(folders__sponsored_by__isnull=False)
    total_created_links_count = sponsored_links.count()

    # handle pagination
    users = apply_pagination(request, users, count=total_users)

    context = {
        'this_page': f'users_{group_name}s',
        'users': users,
        'active_users': active_users,
        'deactivated_users': deactivated_users if request.user.is_staff else None,  # only expose to staff, for unknown historical reasons
        'unactivated_users': unactivated_users,
        'total_created_links_count': total_created_links_count,
        'registrars': registrars,
        'group_name':group_name,
        'pretty_group_name':group_name.replace('_', ' ').capitalize(),
        'user_list_url':f'user_management_manage_{group_name}',
        'reactivate_user_url':f'user_management_manage_single_{group_name}_reactivate',
        'single_user_url':f'user_management_manage_single_{group_name}',
        'delete_user_url':f'user_management_manage_single_{group_name}_delete',
        'add_user_url':f'user_management_{group_name}_add_user',
        'add_multiple_users_url':f'user_management_{group_name}_add_multiple_users',
        'sort': sort,
        'search_query': search_query,
        'registrar_filter': registrar_filter,
        'status': status,
        'sponsorship_status': sponsorship_status
    }
    context['pretty_group_name_plural'] = context['pretty_group_name'] + "s"

    return render_user_management(request, 'user_management/manage_users.html', context, group_name=group_name)


def edit_user_in_group(request, user_id, group_name):
    """
        Edit particular user with given group name.
    """

    target_user = get_object_or_404(LinkUser, id=user_id)

    if request.user.is_registrar_user():
        # registrar users can edit their sponsored users,
        # and users who belong to any of their registrar's organizations
        sponsorships = target_user.sponsorships.filter(registrar=request.user.registrar)
        user_org_affiliations = UserOrganizationAffiliation.objects.filter(user=target_user).all()
        registrar_orgs = Organization.objects.filter(registrar=request.user.registrar)
        affiliations = user_org_affiliations.filter(organization__in=registrar_orgs)

        if not sponsorships and len(affiliations) == 0:
            return HttpResponseForbidden()

    elif request.user.is_organization_user:
        # org users can only edit their members in the same orgs
        sponsorships = None
        user_org_affiliations = UserOrganizationAffiliation.objects.filter(user=target_user)
        affiliations = user_org_affiliations.filter(organization__in=request.user.organizations.all())

        if len(affiliations) == 0:
            return HttpResponseForbidden()

    else:
        # Must be admin user
        sponsorships = target_user.sponsorships.all().order_by('status', 'registrar__name')
        affiliations = UserOrganizationAffiliation.objects.filter(user=target_user)

    context = {
        'target_user': target_user,
        'group_name': group_name,
        'this_page': f'users_{group_name}s',
        'pretty_group_name': group_name.replace('_', ' ').capitalize(),
        'user_list_url': f'user_management_manage_{group_name}',
        'delete_user_url': f'user_management_manage_single_{group_name}_delete',
        'sponsorships': sponsorships,
        'affiliations': affiliations,
    }

    return render_user_management(request, 'user_management/manage_single_user.html', context)


### ADD USER TO GROUP ###

class UserAddedEmailContext(TypedDict):
    """Template context for new_user_added_by_other.txt (values must be JSON-serializable for bulk Celery tasks)."""
    requester_name: str
    on_behalf_of: NotRequired[str]


class UserConfirmationEmailContext(TypedDict, total=False):
    """Template context for existing-user confirmation emails (values must be JSON-serializable for bulk Celery tasks)."""
    account_settings_page: str
    org: str
    registrar: str
    sponsoring_registrar: str


class BaseAddUserToGroup(UpdateView):
    """
        Base class for views that take an email address and either add a new user, or add the user to
        a given group if they already exist.
    """

    def send_new_user_activation_email(self, form: Form) -> None:
        """Send staff-invited activation email. Override when a registrar applies."""
        send_staff_invited_new_user_email(
            self.object,
            context=self.get_user_added_email_context(form),
            request=self.request,
        )

    def get_user_added_email_on_behalf_of(self, form: Form) -> Organization | Registrar | None:
        """
        Return org/registrar to mention in the new-user email, or None if not applicable.

        When not None, the value is passed as on_behalf_of in the staff-invited new-user email.
        All values must be JSON-serializable (str()'d in get_user_added_email_context) for bulk Celery tasks.
        """
        return None

    def get_user_added_email_context(self, form: Form) -> UserAddedEmailContext:
        context: UserAddedEmailContext = {
            'requester_name': self.request.user.get_full_name(),
        }
        on_behalf_of = self.get_user_added_email_on_behalf_of(form)
        if on_behalf_of is not None:
            context['on_behalf_of'] = str(on_behalf_of)
        return context

    def get_confirmation_email_extra_context(self, form: Form) -> dict[str, str]:
        """
        Return template-specific confirmation context keys, or {} if not applicable.

        Keys must match the variables used in confirmation_email_template
        (e.g. org, registrar, sponsoring_registrar). All values must be
        JSON-serializable strings for bulk Celery tasks.
        """
        return {}

    def get_user_confirmation_email_context(self, form: Form) -> UserConfirmationEmailContext:
        context: UserConfirmationEmailContext = {
            'account_settings_page': self.request.build_absolute_uri(reverse('settings_profile')),
        }
        context.update(self.get_confirmation_email_extra_context(form))
        return context

    def __init__(self, **kwargs):
        super(BaseAddUserToGroup, self).__init__(**kwargs)
        self.extra_context = {}

    def dispatch(self, request, *args, **kwargs):
        """ Before handling a post or get request, make sure that the target user is allowed to be added to the given group. """
        self.object = self.get_object()
        self.is_new = self.object is None
        valid, error_message = self.target_user_valid()
        if not valid:
            self.extra_context['error_message'] = error_message
            return self.form_invalid(None)
        return super(BaseAddUserToGroup, self).dispatch(request, *args, **kwargs)

    def get_form_class(self):
        """ Choose form based on whether target user already exists. """
        return self.new_user_form if self.is_new else self.existing_user_form

    def get_form_kwargs(self):
        """ Add form prefix. (TODO: stop adding form prefixes.) """
        return dict(
            super(BaseAddUserToGroup, self).get_form_kwargs(),
            prefix="a")

    def get_object(self, queryset=None):
        """ Fetch the target user based on the email address in the ?email= get param. """
        if getattr(self, 'object', None):
            return self.object
        user_email = self.request.GET.get('email')
        if user_email:
            return LinkUser.objects.filter(email=user_email.lower()).first()

    def get_initial(self):
        """ Populate form with supplied email address. """
        return dict(
            super(BaseAddUserToGroup, self).get_initial(),
            email=self.request.GET.get('email'))

    def get_context_data(self, **kwargs):
        """ Populate template context with supplied email address. """
        context = dict(
            super(BaseAddUserToGroup, self).get_context_data(**kwargs),
            user_email=self.request.GET.get('email'),
            **self.extra_context)
        return add_user_management_ui(context, self.request)

    def form_valid(self, form):
        """ If form is submitted successfully, show success message and send email to target user. """
        response = super(BaseAddUserToGroup, self).form_valid(form)

        def add_message(level, title, body):
            messages.add_message(
                self.request,
                level,
                format_html('<h4>{}</h4>{}', title, body),
                extra_tags='safe',
            )

        if self.is_new:
            self.send_new_user_activation_email(form)
            add_message(
                messages.SUCCESS,
                "Account created!",
                format_html(
                    "<strong>{}</strong> will receive an email with instructions on how to activate the account and create a password.",
                    self.object.email,
                ),
            )
        else:
            send_user_email(
                self.object.raw_email,
                self.confirmation_email_template,
                self.get_user_confirmation_email_context(form),
            )
            add_message(
                messages.SUCCESS,
                "Success!",
                format_html("<strong>{}</strong> added.", self.object.email),
            )

        return response


class RegistrarAffiliatedAddUserToGroup(BaseAddUserToGroup, ABC):
    """Staff invites tied to a registrar (org, registrar user, sponsorship, bulk org)."""

    @abstractmethod
    def get_invitation_registrar_id(self, form: Form) -> int:
        """Registrar pk for CUSTOM_EMAILS_FOR_REGISTRAR lookup."""

    def send_new_user_activation_email(self, form: Form) -> None:
        send_staff_invited_new_user_email(
            self.object,
            registrar_id=self.get_invitation_registrar_id(form),
            context=self.get_user_added_email_context(form),
            request=self.request,
        )


class AddUserToOrganization(RequireOrgOrRegOrAdminUser, RegistrarAffiliatedAddUserToGroup):
    template_name = 'user_management/user_add_to_organization_confirm.html'
    success_url = reverse_lazy('user_management_manage_organization_user')
    confirmation_email_template = 'email/user_added_to_organization.txt'
    new_user_form = UserFormWithOrganization
    existing_user_form = UserAddOrganizationForm

    def get_confirmation_email_extra_context(self, form: Form) -> dict[str, str]:
        return {'org': str(form.cleaned_data['organizations'])}

    def get_invitation_registrar_id(self, form: Form) -> int:
        return form.cleaned_data['organizations'].registrar_id

    def get_user_added_email_on_behalf_of(self, form: Form) -> Organization:
        return form.cleaned_data['organizations']

    def get_form_kwargs(self):
        """ Filter organizations to those current user can access. """
        return dict(
            super(AddUserToOrganization, self).get_form_kwargs(),
            current_user=self.request.user)

    def target_user_valid(self):
        """ User can only be added to org if they aren't admin or registrar. """
        if self.is_new:
            return True, ""
        if self.object.is_staff:
            return False, f"{self.object} is an admin user and cannot be added to individual organizations."
        if self.object.is_registrar_user():
            return False, f"{self.object} is already a registrar user and cannot be added to individual organizations."
        return True, ""


class AddMultipleUsersToOrganization(RequireOrgOrRegOrAdminUser, RegistrarAffiliatedAddUserToGroup):
    template_name = 'user_management/add_multiple_users_to_org.html'
    success_url = reverse_lazy('user_management_manage_organization_user')
    confirmation_email_template = 'email/user_added_to_organization.txt'
    new_user_form = MultipleUsersFormWithOrganization

    def _enqueue_bulk_emails(
        self,
        users: dict[str, LinkUser],
        *,
        template: str | None,
        context: UserAddedEmailContext | UserConfirmationEmailContext,
        is_new_user: bool,
        registrar_id: int,
    ) -> None:
        host = f"{self.request.scheme}://{self.request.get_host()}"
        for user in users.values():
            try:
                send_user_email_from_bulk_addition.delay(
                    user.raw_email,
                    context,
                    template,
                    host,
                    is_new_user=is_new_user,
                    registrar_id=registrar_id,
                )
            except Exception:
                logger.exception(f"Failed to send email to {user.raw_email}")

    def _send_bulk_new_user_emails(self, form: Form, users: dict[str, LinkUser]) -> None:
        self._enqueue_bulk_emails(
            users,
            template=None,
            context=self.get_user_added_email_context(form),
            is_new_user=True,
            registrar_id=self.get_invitation_registrar_id(form),
        )

    def _send_bulk_confirmation_emails(self, form: Form, users: dict[str, LinkUser]) -> None:
        self._enqueue_bulk_emails(
            users,
            template=self.confirmation_email_template,
            context=self.get_user_confirmation_email_context(form),
            is_new_user=False,
            registrar_id=self.get_invitation_registrar_id(form),
        )

    def form_valid(self, form):
        """
        CSV bulk-add creates or updates many users in one submit.

        Skip BaseAddUserToGroup.form_valid (single-user emails and messages). Call
        super(BaseAddUserToGroup, self) to run only UpdateView's save-and-redirect,
        then send bulk emails and show batch-specific flash messages.
        """
        response = super(BaseAddUserToGroup, self).form_valid(form)

        def add_message(level, title, body):
            messages.add_message(
                self.request,
                level,
                format_html('<h4>{}</h4>{}', title, body),
                extra_tags='safe',
            )

        if form.created_users:
            self._send_bulk_new_user_emails(form, form.created_users)
        if form.updated_users:
            self._send_bulk_confirmation_emails(form, form.updated_users)

        success_message = format_html(
            '{}<br>{}',
            "New users will receive an email with instructions on how to activate their accounts and create a password.",
            "Existing users will receive an email notifying them about their updated organization affiliation.",
        )

        if form.ineligible_users:
            ineligible_user_emails = ", ".join(form.ineligible_users)
            error_message = format_html(
                "The following users were not added to {} because they are "
                "already a registrar user or admin user and cannot be added to an individual organization: {}",
                form.cleaned_data['organizations'],
                ineligible_user_emails,
            )
            if form.created_users or form.updated_users:
                add_message(
                    messages.SUCCESS,
                    "Success!",
                    format_html('{}<br><br>Note: {}', success_message, error_message),
                )
            else:
                add_message(messages.ERROR, "Error!", error_message)
        else:
            add_message(messages.SUCCESS, "Success!", success_message)

        return response

    def get_confirmation_email_extra_context(self, form: Form) -> dict[str, str]:
        return {'org': str(form.cleaned_data['organizations'])}

    def get_invitation_registrar_id(self, form: Form) -> int:
        return form.cleaned_data['organizations'].registrar_id

    def get_user_added_email_on_behalf_of(self, form: Form) -> Organization:
        return form.cleaned_data['organizations']

    def get_form_kwargs(self):
        """ Filter organizations to those current user can access. """
        return dict(
            super(AddMultipleUsersToOrganization, self).get_form_kwargs(),
            request=self.request)

    def target_user_valid(self):
        """ Defaulting to True since we don't need to validate the users on form render for batch upload flow. """
        return True, ""


class AddUserToRegistrar(RequireRegOrAdminUser, RegistrarAffiliatedAddUserToGroup):
    template_name = 'user_management/user_add_to_registrar_confirm.html'
    success_url = reverse_lazy('user_management_manage_registrar_user')
    confirmation_email_template = 'email/user_added_to_registrar.txt'
    new_user_form = UserFormWithRegistrar
    existing_user_form = UserAddRegistrarForm

    def get_confirmation_email_extra_context(self, form: Form) -> dict[str, str]:
        return {'registrar': str(form.cleaned_data['registrar'])}

    def get_invitation_registrar_id(self, form: Form) -> int:
        return form.cleaned_data['registrar'].pk

    def get_user_added_email_on_behalf_of(self, form: Form) -> Registrar:
        return form.cleaned_data['registrar']

    def get_form_kwargs(self):
        """ Filter registrars to those current user can access. """
        return dict(
            super(AddUserToRegistrar, self).get_form_kwargs(),
            current_user=self.request.user)

    def target_user_valid(self):
        """ User can only be added to registrar if they aren't admin or registrar or org user. """
        if self.is_new:
            return True, ""
        if self.object.is_staff:
            return False, f"{self.object} is an admin user and cannot be added to individual registrars."

        # limits that apply just if the current user is a registrar rather than staff
        if self.request.user.is_registrar_user():
            if self.object.is_registrar_user():
                if self.object.registrar == self.request.user.registrar:
                    return False, f"{self.object} is already a registrar user for your registrar."
                else:
                    return False, f"{self.object} is already a member of another registrar and cannot be added to your registrar."
            if self.object.organizations.exclude(registrar=self.request.user.registrar).exists():
                return False, f"{self.object} belongs to organizations that are not controlled by your registrar. You cannot make them a registrar unless they leave those organizations."
        return True, ""


class AddSponsoredUserToRegistrar(RequireRegOrAdminUser, RegistrarAffiliatedAddUserToGroup):
    template_name = 'user_management/user_add_to_sponsoring_registrar_confirm.html'
    success_url = reverse_lazy('user_management_manage_sponsored_user')
    confirmation_email_template = 'email/user_added_to_sponsoring_registrar.txt'
    new_user_form = UserFormWithSponsoringRegistrar
    existing_user_form = UserAddSponsoringRegistrarForm

    def get_confirmation_email_extra_context(self, form: Form) -> dict[str, str]:
        return {'sponsoring_registrar': str(form.cleaned_data['sponsoring_registrars'])}

    def get_invitation_registrar_id(self, form: Form) -> int:
        return form.cleaned_data['sponsoring_registrars'].pk

    def get_user_added_email_on_behalf_of(self, form: Form) -> Registrar:
        return form.cleaned_data['sponsoring_registrars']

    def get_form_kwargs(self):
        """ Filter registrars to those current user can access. """
        return dict(
            super(AddSponsoredUserToRegistrar, self).get_form_kwargs(),
            current_user=self.request.user)

    def target_user_valid(self):
        """ User can only be added to registrar if they aren't already sponsored by the registrar. """
        if self.is_new:
            return True, ""

        if self.request.user.is_registrar_user():
            if self.request.user.registrar in self.object.sponsoring_registrars.all():
                return False, f"{self.object} is already sponsored by your registrar."
        return True, ""


class AddUserToAdmin(RequireAdminUser, BaseAddUserToGroup):
    template_name = 'user_management/user_add_to_admin_confirm.html'
    success_url = reverse_lazy('user_management_manage_admin_user')
    confirmation_email_template = 'email/user_added_to_admin.txt'
    new_user_form = UserFormWithAdmin
    existing_user_form = UserAddAdminForm

    def target_user_valid(self):
        """ Any user can be made into an admin. """
        return True, ""


class AddRegularUser(RequireAdminUser, BaseAddUserToGroup):
    template_name = 'user_management/user_add_confirm.html'
    success_url = reverse_lazy('user_management_manage_user')
    new_user_form = UserForm
    existing_user_form = UserForm

    def target_user_valid(self):
        """ Existing users cannot be added as regular users. """
        return self.is_new, "User already exists."


@user_passes_test_or_403(allow_organization_user)
def organization_user_leave_organization(request, org_id):
    try:
        org = Organization.objects.accessible_to(request.user).get(pk=org_id)
    except Organization.DoesNotExist:
        raise Http404

    context = {'this_page': 'settings', 'user': request.user, 'org': org}

    if request.method == 'POST':
        request.user.organizations.remove(org)
        request.user.save()

        messages.add_message(
            request,
            messages.SUCCESS,
            format_html(
                '<h4>Success.</h4> You are no longer a member of <strong>{}</strong>.',
                org.name,
            ),
            extra_tags='safe',
        )

        if request.user.organizations.exists():
            return HttpResponseRedirect(reverse('settings_affiliations'))
        else:
            return HttpResponseRedirect(reverse('create_link'))

    return render(request, 'user_management/user_leave_confirm.html', context)


@user_passes_test_or_403(allow_staff)
def delete_user_in_group(request, user_id, group_name):
    """
        Delete particular user with given group name.
    """

    target_user = get_object_or_404(LinkUser, id=user_id)

    context = {'target_user': target_user,
               'action': 'deactivate' if target_user.is_confirmed else 'delete',
               'this_page': f'users_{group_name}s'}

    if request.method == 'POST':
        if target_user.is_confirmed:
            target_user.is_active = False
            target_user.organizations.clear()
            target_user.registrar = None
            target_user.save()
        else:
            target_user.delete()

        return HttpResponseRedirect(reverse(f'user_management_manage_{group_name}'))

    return render(request, 'user_management/user_delete_confirm.html', context)


@user_passes_test_or_403(allow_staff_registrar_or_org_user)
def manage_single_organization_user_remove(request, user_id):
    """
        Remove an organization user from an org.
    """
    target_user = get_object_or_404(LinkUser, id=user_id)
    if not request.user.shares_scope_with_user(target_user):
        return HttpResponseForbidden()

    if request.method == 'POST':
        affiliation = get_object_or_404(UserOrganizationAffiliation, id=request.POST.get('affiliation'))
        if not request.user.can_edit_organization(affiliation.organization):
            return HttpResponseForbidden()

        affiliation.delete()

        # special case -- user demoted themselves, can't see page anymore
        if request.user == target_user and not target_user.organizations.exists():
            return HttpResponseRedirect(reverse('create_link'))

    return HttpResponseRedirect(reverse('user_management_manage_organization_user'))


@user_passes_test_or_403(allow_staff_registrar_or_org_user)
def manage_single_organization_user_expiration_date(request, user_id, organization_id):
    """
        Modify the affiliation expiration date of an org user
    """
    target_user = get_object_or_404(LinkUser, id=user_id)
    organization = get_object_or_404(Organization, id=organization_id)

    if not request.user.can_edit_organization(organization) or not request.user.shares_scope_with_user(target_user):
        return HttpResponseForbidden()

    affiliation = get_object_or_404(UserOrganizationAffiliation, organization=organization, user=target_user)
    
    if request.method == 'POST':
        expires_at = request.POST.get("expires_at") or None
        affiliation.expires_at = expires_at
        affiliation.save()
        return HttpResponseRedirect(reverse('user_management_manage_single_organization_user', args=[user_id]))

    return render(request, 'user_management/manage_organization_affiliation_expiration.html', {
        'user': target_user,
        'organization_id': organization.id
    })


@user_passes_test_or_403(allow_registrar)
def manage_single_registrar_user_remove(request, user_id):
    """
        Remove a registrar user from a registrar.
    """

    target_user = get_object_or_404(LinkUser, id=user_id)

    # Registrar users can only edit their own registrar users
    if request.user.registrar_id != target_user.registrar_id:
        return HttpResponseForbidden()

    context = {'target_user': target_user,
               'this_page': 'organization_user'}

    if request.method == 'POST':
        target_user.registrar = None
        target_user.save()

        # special case -- user demoted themselves, can't see page anymore
        if request.user == target_user:
            return HttpResponseRedirect(reverse('create_link'))

        return HttpResponseRedirect(reverse('user_management_manage_registrar_user'))

    return render(request, 'user_management/user_remove_registrar_confirm.html', context)


def toggle_status(request, user_id, registrar_id, status):
    target_user = get_object_or_404(LinkUser, id=user_id)
    registrar = get_object_or_404(Registrar, id=registrar_id)
    sponsorship = get_object_or_404(Sponsorship, user=target_user, registrar=registrar)

    # Registrar users can only edit their own sponsored users,
    # and can only deactivate their own sponsorships
    if request.user.is_registrar_user() and \
        (request.user.registrar not in target_user.sponsoring_registrars.all() or
         str(request.user.registrar_id) != registrar_id):
        return HttpResponseForbidden()

    if request.method == 'POST':
        sponsorship.status = status
        sponsorship.save()
        return HttpResponseRedirect(reverse('user_management_manage_single_sponsored_user', args=[user_id]))

    return render(request, f"user_management/user_{'readd' if status == 'active' else 'remove'}_sponsored_confirm.html", {'target_user': target_user, 'registrar': registrar})


@user_passes_test_or_403(allow_staff_or_registrar)
def manage_single_sponsored_user_remove(request, user_id, registrar_id):
    """
        Deactivate an active sponsorship for a user
    """
    return toggle_status(request, user_id, registrar_id, 'inactive')


@user_passes_test_or_403(allow_staff_or_registrar)
def manage_single_sponsored_user_readd(request, user_id, registrar_id):
    """
        Reactivate an inactive sponsorship for a user
    """
    return toggle_status(request, user_id, registrar_id, 'active')


@user_passes_test_or_403(allow_staff_or_registrar)
def manage_single_sponsored_user_links(request, user_id, registrar_id):
    target_user = get_object_or_404(LinkUser, id=user_id)
    registrar =  get_object_or_404(Registrar, id=registrar_id)

    # Registrar users can only see links belonging to their own sponsorships
    if request.user.is_registrar_user() and \
        (request.user.registrar not in target_user.sponsoring_registrars.all() or
         str(request.user.registrar_id) != registrar_id):
        return HttpResponseForbidden()

    folders = Folder.objects.filter(owned_by=target_user, sponsored_by=registrar)
    links = Link.objects.filter(folders__in=folders).select_related('capture_job').prefetch_related('captures').order_by('-creation_timestamp')
    links = apply_pagination(request, links)

    return render_user_management(request, 'user_management/manage_single_user_links.html', {
        'this_page': 'users_sponsored_users',
        'target_user': target_user,
        'registrar': registrar,
        'links': links
    })


@user_passes_test_or_403(allow_staff_or_registrar)
def manage_single_sponsored_user_expiration_date(request, user_id, registrar_id):
    """
        Modify the sponsorship expiration date of a user
    """
    target_user = get_object_or_404(LinkUser, id=user_id)
    registrar = get_object_or_404(Registrar, id=registrar_id)
    sponsorship = get_object_or_404(Sponsorship, user=target_user, registrar=registrar)

    # Registrar users can only edit their own sponsored users
    if request.user.is_registrar_user() and \
        (request.user.registrar not in target_user.sponsoring_registrars.all() or
         str(request.user.registrar_id) != registrar_id):
        return HttpResponseForbidden()
    
    if request.method == 'POST':
        expires_at = request.POST.get("expires_at") or None
        sponsorship.expires_at = expires_at
        sponsorship.save()
        return HttpResponseRedirect(reverse('user_management_manage_single_sponsored_user', args=[user_id]))

    return render(request, 'user_management/manage_sponsorship_affiliation_expiration.html', {
        'user': target_user,
        'registrar_id': registrar_id
    })


@user_passes_test_or_403(allow_staff)
def manage_single_admin_user_remove(request, user_id):
    """
        Basically demote a admin to a regular user.
    """

    target_user = get_object_or_404(LinkUser, id=user_id)

    context = {'target_user': target_user,
               'this_page': 'users_admin_user'}

    if request.method == 'POST':
        target_user.is_staff = False
        target_user.save()

        # special case -- user demoted themselves, can't see page anymore
        if request.user == target_user:
            return HttpResponseRedirect(reverse('create_link'))

        return HttpResponseRedirect(reverse('user_management_manage_admin_user'))

    return render(request, 'user_management/user_remove_admin_confirm.html', context)


@user_passes_test_or_403(allow_staff)
def reactive_user_in_group(request, user_id, group_name):
    """
        Reactivate particular user with given group name.
    """

    target_user = get_object_or_404(LinkUser, id=user_id)

    context = {'target_user': target_user,
               'this_page': f'users_{group_name}s'}

    if request.method == 'POST':
        target_user.is_active = True
        target_user.save()

        return HttpResponseRedirect(reverse(f'user_management_manage_{group_name}'))

    return render(request, 'user_management/user_reactivate_confirm.html', context)


def not_active(request):
    """
    Informing a user that their account is not active.
    """
    email = request.session.get('email','')
    if request.method == 'POST':
        target_user = get_object_or_404(LinkUser, email=email)
        email_new_user(request, target_user)

        messages.add_message(request, messages.INFO, 'Check your email for activation instructions.')
        return HttpResponseRedirect(reverse('user_management_limited_login'))
    else:
        context = {}
        context.update(csrf(request))
        return render(request, 'registration/not_active.html', context)


@user_passes_test_or_403(allow_staff_registrar_or_org_user)
def resend_activation(request, user_id):
    """
    Sends a user another account activation email.
    """
    target_user = get_object_or_404(LinkUser, id=user_id)
    if not request.user.shares_scope_with_user(target_user):
        raise PermissionDenied
    email_new_user(request, target_user)
    return render(request, 'user_management/activation-email.html', {"email": target_user.email})


def account_is_deactivated(request):
    """
    Informing a user that their account has been deactivated.
    """
    return render(request, 'user_management/deactivated.html')


def get_sitewide_cookie_domain(request):
    return '.' + request.get_host().split(':')[0]  # remove port


def logout(request):
    if request.method == 'POST':
        return auth_views.LogoutView.as_view(template_name='registration/logout_success.html')(request)
    return render(request, "registration/logout.html")


@ratelimit(rate=settings.LOGIN_MINUTE_LIMIT, block=True, key=ratelimit_ip_key)
@sensitive_post_parameters()
@never_cache
def limited_login(request, template_name='registration/login.html',
          redirect_field_name=REDIRECT_FIELD_NAME,
          authentication_form=AuthenticationForm,
          extra_context=None):
    """
    Displays the login form and handles the login action.

    We wrap the default Django view to add some custom redirects for different user statuses.
    """

    if request.method == "POST" and not request.user.is_authenticated:
        username = request.POST.get('username', '').lower()
        try:
            target_user = LinkUser.objects.get(email=username)
        except LinkUser.DoesNotExist:
            target_user = None
        if target_user:
            if not target_user.is_confirmed:
                request.session['email'] = target_user.email
                return HttpResponseRedirect(reverse('user_management_not_active'))
            if not target_user.is_active:
                return HttpResponseRedirect(reverse('user_management_account_is_deactivated'))

    class LoginForm(authentication_form):
        def __init__(self, *args, **kwargs):
            super(LoginForm, self).__init__(*args, **kwargs)
            self.fields['username'].widget.attrs['autofocus'] = ''

        def clean_username(self):
            return self.cleaned_data.get('username', '').lower()


    return auth_views.LoginView.as_view(template_name=template_name, redirect_field_name=redirect_field_name, authentication_form=LoginForm, extra_context=extra_context, redirect_authenticated_user=True)(request)


class PasswordResetConfirmView(auth_views.PasswordResetConfirmView):
    """
    Django's view deletes the reset token from the session after saving the new
    password, and raises KeyError if the token is already gone.

    It is gone when the browser is logged in as the user whose password is being
    reset: saving the user makes simple_history read request.user to record who
    made the change, and Django's session check, finding the password hash
    changed, flushes the session, reset token included. The password is saved
    by then and the session is logged out, as any other session of that user
    would be, so the user is sent on to the completion page.
    """
    def form_valid(self, form):
        user = form.save()
        self.request.session.pop(auth_views.INTERNAL_RESET_SESSION_TOKEN, None)
        if self.post_reset_login:
            auth_login(self.request, user, self.post_reset_login_backend)
        # skip Django's form_valid, which this replaces, for FormView's redirect
        return super(auth_views.PasswordResetConfirmView, self).form_valid(form)


def reset_password(request):
    """
        Displays the reset password form.

        We wrap the default Django view to add autofocus to the email field,
        to handle the logic for unconfirmed users activating their account,
        and a custom redirect if deactivated users try to reset their password.
    """
    class OurPasswordResetForm(PasswordResetForm):
        def __init__(self, *args, **kwargs):
            super(PasswordResetForm, self).__init__(*args, **kwargs)
            self.fields['email'].widget.attrs['autofocus'] = ''

        def clean_username(self):
            return self.cleaned_data.get('username', '').lower()

    if request.method == "POST":
        email = request.POST.get('email', '').lower()
        clean_email = remove_control_characters(email)

        # Reject emails containing control characters before querying Postgres. Bots tend to submit these.
        if email != clean_email:
            target_user = None
        else:
            target_user = LinkUser.objects.filter(email=email).first()

        if target_user:
            if not target_user.is_confirmed:
                # Same activation URL as sign-up; copy matches the password-reset form they used.
                send_user_email(
                    target_user.raw_email,
                    'email/unactivated_user_reset_email.txt',
                    get_activation_email_context(target_user, request=request),
                )
            if target_user.is_confirmed and not target_user.is_active:
                return HttpResponseRedirect(reverse('user_management_account_is_deactivated'))

    return auth_views.PasswordResetView.as_view(form_class=OurPasswordResetForm)(request)

def redirect_to_reset(request, token):
    """
        Perma used to use custom account-activation logic; now we reuse the reset password flow.
        Redirect users following the old-style activation links to a page where they can
        request a new-style activation link.
    """
    return HttpResponseRedirect(reverse('password_reset_confirm', args=['0', token]))
