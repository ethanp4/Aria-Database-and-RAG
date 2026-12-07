from .models import Profile

# this gets the profile info from the session and makes it available in templates.
# One query for a signed-in visitor, none for a guest (this runs on every page).
def current_profile(request):
    account_id = request.session.get('account_id')
    profile = (
        Profile.objects.filter(account_id=account_id).order_by('profile_id').first()
        if account_id
        else None
    )
    return {"profile": profile}

def account_info(request):
    account_id = request.session.get('account_id')
    username = request.session.get('username')
    return {"account_id": account_id, "username": username}
