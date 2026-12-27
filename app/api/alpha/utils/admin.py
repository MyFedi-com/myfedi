from sqlalchemy import desc, asc

from app.api.alpha.views import registration_view
from app.utils import authorise_api_user, user_access
from app.local_only import found_here, without_local_only_actors
from app.models import UserRegistration, User
import app.shared.registration as shared_registration
from app.permissions import domain_clause, domains_for


def get_registration_list(auth, data):
    user = authorise_api_user(auth, return_type='model')

    # an instance-wide holder sees every application; a holder on some domains, those of accounts homed there
    domains = domains_for("approve registrations", user.id)
    if domains is not None and not domains:
        raise Exception("Insufficient permissions to manage registrations")
    
    limit = data["limit"] if "limit" in data else 30
    page = data["page"] if "page" in data else 1
    pending_only = data["pending_only"] if "pending_only" in data else True
    sort = data["sort"] if "sort" in data else "New"

    # the onion's applicants are approved on the onion, as in the web queue
    registrations = without_local_only_actors(UserRegistration.query.join(User, User.id == UserRegistration.user_id)
                                              .filter(domain_clause(User.site_domain_id, domains)), User, True)
    if pending_only:
        registrations = registrations.filter(UserRegistration.status == 0)
    order = desc if sort == "New" else asc
    registrations = registrations.order_by(order(UserRegistration.created_at))
    
    registrations = registrations.paginate(page=page, per_page=limit, error_out=False)

    registration_list = []
    for registration in registrations:
        registration_list.append(registration_view(registration))
    
    return {"registrations": registration_list}


def put_registration_approve(auth, data):
    user = authorise_api_user(auth, return_type='model')

    if domains_for("approve registrations", user.id) == frozenset():
        raise Exception("Insufficient permissions to manage registrations")
    
    new_user_id = data["user_id"]
    approve = data["approve"]
    
    new_user = found_here(User, new_user_id)   # hidden here or nobody's: one answer
    if new_user is not None and not user_access("approve registrations", user.id, on=new_user):
        raise Exception("Insufficient permissions to manage registrations")   # another domain's application
    registration = UserRegistration.query.filter_by(status=0, user_id=new_user.id).first() if new_user else None

    if not registration:
        raise Exception("Problem finding registration for this user")

    if approve:
        shared_registration.approve_registration(new_user, user)
    else:
        shared_registration.deny_registration(new_user, user)
